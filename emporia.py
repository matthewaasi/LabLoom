"""Emporia cloud access for the Vue monitor and EV charger integrations.

Emporia has no public API-key program, so LabLoom signs in with the account
email and password through the same AWS Cognito flow used by the Emporia app
and its official MCP server, then calls api.emporiaenergy.com with the
resulting id token. Tokens are cached per account and refreshed before they
expire; a rejected token triggers one fresh sign-in and a single retry.
"""
import http.client
import hashlib
import hmac
import secrets
from weakref import WeakValueDictionary
import json
import ssl
from base64 import urlsafe_b64decode
from threading import Lock
from time import time
from urllib.parse import urlencode

from adapters import Client, ServiceError

API_HOST = 'api.emporiaenergy.com'
COGNITO_HOST = 'cognito-idp.us-east-2.amazonaws.com'
CLIENT_ID = '4qte47jbstod8apnfic0bunmrq'  # the Emporia app's Cognito client
SKEW = 300  # refresh this many seconds before the token expires
LIMIT = 2_000_000
TLS = ssl.create_default_context()

TOKENS = {}
LOCK = Lock()
ACCOUNT_LOCKS = WeakValueDictionary()
CACHE_KEY = secrets.token_bytes(32)


class EmporiaError(ValueError):
    """An Emporia sign-in or API failure with a message safe to show on a card."""


def _cognito(body):
    connection = http.client.HTTPSConnection(COGNITO_HOST, timeout=15, context=TLS)
    try:
        connection.request('POST', '/', json.dumps(body), {
            'Content-Type': 'application/x-amz-json-1.1',
            'X-Amz-Target': 'AWSCognitoIdentityProviderService.InitiateAuth'})
        response = connection.getresponse()
        try:
            data = json.loads(response.read(LIMIT))
        except ValueError:
            raise EmporiaError('Emporia sign-in did not return JSON.') from None
    except (OSError, http.client.HTTPException):
        raise EmporiaError('Emporia sign-in could not reach the sign-in service. Try again shortly.') from None
    finally:
        connection.close()
    if not isinstance(data, dict):
        raise EmporiaError('Emporia sign-in failed (unexpected response).')
    if response.status != 200 or 'AuthenticationResult' not in data:
        raise EmporiaError(_sign_in_message(data.get('__type', '')))
    return data['AuthenticationResult']


def _sign_in_message(kind):
    if kind in ('NotAuthorizedException', 'UserNotFoundException', 'UserNotConfirmedException',
                'PasswordResetRequiredException'):
        return 'Emporia rejected the account email or password.'
    return f'Emporia sign-in failed ({kind or "unexpected response"}).'


def _expiry(result):
    # The id token carries its own expiry; ExpiresIn is the fallback.
    try:
        payload = result['IdToken'].split('.')[1]
        claims = json.loads(urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        if isinstance(claims.get('exp'), (int, float)):
            return float(claims['exp'])
    except (AttributeError, IndexError, KeyError, ValueError, TypeError):
        pass
    return time() + float(result.get('ExpiresIn') or 3600)


def _store(email, result, fingerprint, refresh_token=None):
    id_token = result.get('IdToken')
    if not id_token:
        raise EmporiaError('Emporia sign-in did not return an id token.')
    entry = {'id_token': id_token, 'refresh_token': result.get('RefreshToken') or refresh_token,
             'expiry': _expiry(result), 'fingerprint': fingerprint}
    with LOCK:
        TOKENS[email] = entry
    return entry


def tokens(email, password):
    """Return a valid id-token entry for the account, signing in or refreshing as needed."""
    fingerprint = hmac.digest(CACHE_KEY, password.encode(), hashlib.sha256)
    with LOCK:
        account_lock = ACCOUNT_LOCKS.setdefault(email, Lock())
    with account_lock:
        with LOCK:
            cached = TOKENS.get(email)
        if cached and not hmac.compare_digest(cached['fingerprint'], fingerprint):
            cached = None
        if cached and cached['expiry'] - SKEW > time():
            return cached
        if cached and cached.get('refresh_token'):
            try:
                result = _cognito({'AuthFlow': 'REFRESH_TOKEN_AUTH', 'ClientId': CLIENT_ID,
                                   'AuthParameters': {'REFRESH_TOKEN': cached['refresh_token']}})
            except (EmporiaError, OSError, http.client.HTTPException):
                pass  # the refresh token is no longer valid or the refresh failed transiently; fall through to a full sign-in
            else:
                return _store(email, result, fingerprint, refresh_token=cached['refresh_token'])
        return _store(email, _cognito({'AuthFlow': 'USER_PASSWORD_AUTH', 'ClientId': CLIENT_ID,
                                       'AuthParameters': {'USERNAME': email, 'PASSWORD': password}}), fingerprint)


def invalidate(email, rejected=None):
    with LOCK:
        if rejected is None or TOKENS.get(email, {}).get('id_token') == rejected:
            TOKENS.pop(email, None)


def request(path, params=None, *, email, password, legacy=False, client=None):
    """GET a JSON document from the Emporia cloud, retrying once after a token rejection."""
    for attempt in (1, 2):
        token = tokens(email, password)['id_token']
        headers = {'Accept': 'application/json', 'User-Agent': 'LabLoom'}
        if legacy:
            headers['AuthToken'] = token
        else:
            headers['Authorization'] = f'Bearer {token}'
        target = path + ('?' + urlencode(params) if params else '')
        connection = client or Client({'url': 'https://' + API_HOST})
        try:
            return connection.request(target, headers=headers, timeout=15, limit=LIMIT)
        except ServiceError as error:
            if error.status not in (401, 403):
                raise EmporiaError(f'Emporia returned HTTP {error.status}. Try again shortly.') from None
            invalidate(email, token)
            if attempt == 1:
                continue
            raise EmporiaError('Emporia rejected the session. Verify the account email and password.')
        except json.JSONDecodeError:
            raise EmporiaError('Emporia did not return JSON. The cloud API may be changing.') from None
        except (OSError, http.client.HTTPException):
            raise EmporiaError('Emporia could not reach the cloud API. Try again shortly.') from None
        finally:
            if client is None:
                connection.close()

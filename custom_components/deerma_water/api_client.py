"""Async cloud API, retaining upstream endpoints and request shapes."""
import aiohttp
import asyncio
import secrets
import time
from .const import API_BASE_URL, APP_ID

class APIError(Exception):
    """Cloud unavailable or incompatible response."""
    def __init__(self, message, *, http_status=None, code=None):
        super().__init__(message)
        self.http_status = http_status
        # Do not retain arbitrary vendor messages, payloads or credentials.
        self.code = code if type(code) is int else None

class AuthError(APIError):
    """The server explicitly rejected authentication (401)."""

class ForbiddenError(APIError):
    """Resource permission denied; this does not prove session expiry."""

def normalize_phone(phone):
    phone = phone.strip().replace(' ', '').replace('-', '')
    if phone.startswith('+'): return phone
    if phone.startswith('86') and len(phone) == 13: return '+' + phone
    if len(phone) == 11 and phone.startswith('1'): return '+86' + phone
    raise ValueError('Use an international phone number')

class DeermaAPIClient:
    def __init__(self, session, token=None, *, refresh_token=None, user_id=None,
                 registration_id=None, on_session_updated=None):
        self.session, self.token = session, token
        self.refresh_token = refresh_token if isinstance(refresh_token, str) and refresh_token else None
        self.user_id = user_id if isinstance(user_id, str) and user_id else None
        self.registration_id = registration_id if isinstance(registration_id, str) and registration_id else None
        self.on_session_updated = on_session_updated
        self._refresh_lock = asyncio.Lock()
        self._refresh_retry_at = 0
        self._refresh_rejected = False
        self.refresh_count = 0
        self.last_refresh_result = 'not_attempted'
        self._session_needs_save = False

    @property
    def session_data(self):
        """Only vendor-issued credentials, never an account/password/SMS code."""
        data = {'access_token': self.token}
        if self.refresh_token:
            data['refresh_token'] = self.refresh_token
        if self.user_id:
            data['user_id'] = self.user_id
        if self.registration_id:
            data['registration_id'] = self.registration_id
        return data

    @property
    def can_refresh(self):
        return bool(self.refresh_token and self.user_id)

    async def request(self, method, path, *, data=None, params=None, auth=True, renew=True):
        if auth:
            self._persist_session()
        if auth and self._refresh_rejected:
            raise AuthError('Session renewal requires reauthentication')
        failed_token = self.token
        try:
            return await self._request_once(method, path, data=data, params=params, auth=auth)
        except AuthError:
            # Only retry read requests. Device writes use MQTT and are never replayed.
            if not auth or not renew or method.upper() != 'GET' or not self.can_refresh:
                raise
        await self._renew_session(failed_token)
        self._persist_session()
        return await self._request_once(method, path, data=data, params=params, auth=auth)

    async def _renew_session(self, failed_token):
        """Renew once per rejected access token, with bounded transient retries."""
        async with self._refresh_lock:
            if failed_token != self.token:
                return
            if self._refresh_rejected or not self.can_refresh:
                raise AuthError('Session renewal requires reauthentication')
            if time.monotonic() < self._refresh_retry_at:
                raise APIError('Session renewal is temporarily deferred')
            self._refresh_retry_at = time.monotonic() + 60
            try:
                # Protocol extracted from the official Android 2.2.0 client;
                # this is our implementation, not published vendor sample code.
                data = await self._request_once('PATCH', '/api/app/session', auth=True, data={
                    'refreshToken': self.refresh_token, 'userID': self.user_id,
                    'registrationId': self.registration_id})
                if not isinstance(data, dict) or not all(
                    isinstance(data.get(key), str) and data[key]
                    for key in ('accessToken', 'refreshToken')
                ):
                    raise APIError('Missing renewed session')
                token_type = data.get('tokenType', 'Bearer')
                if not isinstance(token_type, str) or token_type.lower() != 'bearer':
                    raise APIError('Unsupported session token type')
            except AuthError:
                self._refresh_rejected = True
                self.last_refresh_result = 'rejected'
                raise
            except APIError:
                self.last_refresh_result = 'temporary_failure'
                raise
            self.token, self.refresh_token = data['accessToken'], data['refreshToken']
            self.refresh_count += 1
            self._session_needs_save = True
            # The HA callback is synchronous: update both credentials together
            # before any retried request can use the rotated access token.
            self._persist_session()

    def _persist_session(self):
        if not self._session_needs_save:
            return
        try:
            if self.on_session_updated:
                self.on_session_updated(self.session_data)
        except Exception:
            # Keep the rotated pair in memory; retry saving before any further
            # authenticated request, never rotate again just to fix persistence.
            self.last_refresh_result = 'persistence_failure'
            raise APIError('Could not save renewed session') from None
        self._session_needs_save = False
        self.last_refresh_result = 'success'

    async def _request_once(self, method, path, *, data=None, params=None, auth=True):
        headers = {'app_id': APP_ID, 'accept-language': 'zh-CN', 'user-agent': 'okhttp/4.12.0'}
        if auth:
            if not self.token: raise AuthError('Authentication required')
            headers['authorization'] = 'Bearer ' + self.token
        try:
            async with self.session.request(method, API_BASE_URL + path, headers=headers,
                    json=data, params=params, timeout=aiohttp.ClientTimeout(total=20)) as response:
                if response.status == 401:
                    raise AuthError('Authentication required', http_status=401)
                if response.status == 403:
                    raise ForbiddenError('Access denied', http_status=403)
                response.raise_for_status()
                result = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise APIError('Cloud request failed') from None
        if not isinstance(result, dict): raise APIError('Unexpected cloud response')
        code = result.get('code')
        if isinstance(code, str) and code.isascii() and code.isdecimal():
            code = int(code) if len(code) < 10 else None
        elif type(code) is not int:
            code = None
        if code == 401:
            raise AuthError('Authentication required', http_status=response.status, code=401)
        if code == 403:
            raise ForbiddenError('Access denied', http_status=response.status, code=403)
        if code != 0 and result.get('success') is not True:
            raise APIError('Cloud rejected request', http_status=response.status, code=code)
        return result.get('data')

    async def login(self, phone, pin, mode):
        registration_id = self.registration_id or secrets.token_hex(9)
        data = await self.request('POST', '/api/app/session/', auth=False, data={
            'account': normalize_phone(phone), 'language': 'zh-CN', 'pin': pin,
            'registrationId': registration_id, 'system': 'android', 'verify': mode})
        if not isinstance(data, dict) or not isinstance(data.get('accessToken'), str) or not data['accessToken']:
            raise APIError('Missing login session')
        self.token = data['accessToken']
        refresh = data.get('refreshToken')
        self.refresh_token = refresh if isinstance(refresh, str) and refresh else None
        # Official LoginResp stores userID as the renewal user, not enduser_id.
        user_id = data.get('userID')
        self.user_id = user_id if isinstance(user_id, str) and user_id else None
        self.registration_id = registration_id
        self._refresh_rejected = False
        self._refresh_retry_at = 0
        return self.token

    async def request_captcha(self, phone):
        await self.request('POST', '/api/app/captcha', auth=False, data={
            'account': normalize_phone(phone), 'accountType': 'mobile', 'areaCode': '+86', 'captchaType': 'login'})

    async def devices(self):
        rooms = await self.request('GET', '/api/app/devices/')
        if not isinstance(rooms, list): raise APIError('Unexpected device list')
        if any(not isinstance(room.get('devices', []), list) for room in rooms if isinstance(room, dict)):
            raise APIError('Unexpected room device list')
        return [device for room in rooms if isinstance(room, dict)
                for device in room.get('devices', []) if isinstance(device, dict)]

    async def mqtt_config(self, identifier):
        result = await self.request('GET', f'/api/app/devices/{identifier}/mqtt')
        if not isinstance(result, dict) or not result.get('host') or not result.get('clientID'):
            raise APIError('Missing MQTT configuration')
        return result

    async def total_water(self, identifier):
        # Optional/unsupported statistics must not rotate the account session.
        # The coordinator confirms a 401 using devices(), which can renew it.
        data = await self.request('GET', f'/api/app/devices/{identifier}/totalWater',
                                  params={'product_type': 'WaterPurifier'}, renew=False)
        if not isinstance(data, dict): raise APIError('Unexpected usage response')
        return data

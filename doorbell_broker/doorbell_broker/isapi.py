"""Client for the door station's ISAPI interface.

Every request answers a fresh digest challenge, as `curl --digest` does: this doorbell stopped
accepting a client that reused one.
"""

import asyncio
import hashlib
import os
import re

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=6)


class DoorbellError(Exception):
    pass


class AuthError(DoorbellError):
    """The login was rejected. Further tries could lock the doorbell, so none are made."""


def digest_header(challenge, method, uri, user, password, cnonce=None):
    """Builds an Authorization header answering a WWW-Authenticate digest challenge."""
    if not challenge or not challenge.lstrip().lower().startswith("digest"):
        raise DoorbellError("the doorbell did not offer a digest login")
    params = {
        m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3)
        for m in re.finditer(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', challenge.lstrip()[6:])
    }
    algorithm = params.get("algorithm", "MD5")
    hasher = hashlib.sha256 if algorithm.upper().startswith("SHA-256") else hashlib.md5

    def digest(text):
        return hasher(text.encode()).hexdigest()

    realm, nonce = params["realm"], params["nonce"]
    cnonce = cnonce or os.urandom(8).hex()
    ha1 = digest(f"{user}:{realm}:{password}")
    if algorithm.lower().endswith("-sess"):
        ha1 = digest(f"{ha1}:{nonce}:{cnonce}")
    ha2 = digest(f"{method}:{uri}")
    qop = "auth" if "auth" in [q.strip() for q in params.get("qop", "").split(",")] else None
    nc = "00000001"
    response = digest(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}" if qop else f"{ha1}:{nonce}:{ha2}")
    header = (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", '
              f'response="{response}", algorithm={algorithm}')
    if qop:
        header += f', qop={qop}, nc={nc}, cnonce="{cnonce}"'
    if "opaque" in params:
        header += f', opaque="{params["opaque"]}"'
    return header


def xml_value(body, tag):
    match = re.search(rf"<{tag}(?:\s[^>]*)?>([^<]*)</{tag}>", body)
    return match.group(1).strip() if match else None


def error_in(body):
    """The failure an ISAPI ResponseStatus (XML or JSON) reports, or None."""
    code = xml_value(body, "statusCode")
    if code is None:
        match = re.search(r'"statusCode"\s*:\s*(\d+)', body)
        code = match.group(1) if match else None
    if code is None or not code.isdigit() or int(code) <= 1:
        return None
    parts = []
    for name in ("statusString", "subStatusCode"):
        value = xml_value(body, name)
        if value is None:
            match = re.search(rf'"{name}"\s*:\s*"([^"]*)"', body)
            value = match.group(1) if match else None
        if value:
            parts.append(value)
    return " / ".join(parts) or f"status code {code}"


def parse_call_status(body):
    match = re.search(r'"status"\s*:\s*"(\w+)"', body)
    value = match.group(1) if match else ""
    return value if value in ("idle", "ring", "onCall") else "unknown"


class Doorbell:
    def __init__(self, host, user, password):
        self.host, self.user = host, user
        self._password = password
        self.login_blocked = False
        self._session = None

    async def __aenter__(self):
        # A new connection per request, like curl.
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(force_close=True), timeout=TIMEOUT)
        return self

    async def __aexit__(self, *exc):
        await self._session.close()

    def authorization(self, challenge, method, path):
        return digest_header(challenge, method, path, self.user, self._password)

    def block_login(self):
        self.login_blocked = True
        return AuthError("the doorbell rejected the login. No more attempts will be made; "
                         "check the password and restart")

    async def request(self, method, path, body=None, content_type=None):
        if self.login_blocked:
            raise AuthError("stopped after a rejected login")
        url = f"http://{self.host}{path}"
        try:
            # Ask for a challenge first. A command is only sent along with the login.
            async with self._session.request(method, url, allow_redirects=False) as first:
                status, challenge = first.status, first.headers.get("WWW-Authenticate")
                text = await first.text(errors="replace")
            if status == 401:
                headers = {"Authorization": self.authorization(challenge, method, path)}
                if content_type:
                    headers["Content-Type"] = content_type
                async with self._session.request(
                        method, url, data=body, headers=headers, allow_redirects=False) as reply:
                    status = reply.status
                    text = await reply.text(errors="replace")
                if status == 401:
                    raise self.block_login()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise DoorbellError(f"{method} {path}: {type(error).__name__} {error}".strip()) from error
        problem = error_in(text)
        if not 200 <= status < 300:
            raise DoorbellError(problem or f"HTTP {status}")
        if problem:
            raise DoorbellError(problem)
        return text

    async def call_status(self):
        return parse_call_status(await self.request("GET", "/ISAPI/VideoIntercom/callStatus?format=json"))

    async def snapshot(self, channel="102"):
        """Downloads a single JPEG snapshot using a fresh Digest challenge."""
        if self.login_blocked:
            raise AuthError("stopped after a rejected login")
        path = f"/ISAPI/Streaming/channels/{channel}/picture"
        url = f"http://{self.host}{path}"
        try:
            async with self._session.request("GET", url, allow_redirects=False) as first:
                status, challenge = first.status, first.headers.get("WWW-Authenticate")
                data = await first.read()
            if status == 401:
                headers = {"Authorization": self.authorization(challenge, "GET", path)}
                async with self._session.request(
                    "GET", url, headers=headers, allow_redirects=False
                ) as reply:
                    status = reply.status
                    data = await reply.read()
                if status == 401:
                    raise self.block_login()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise DoorbellError(f"GET {path}: {type(error).__name__} {error}".strip()) from error
        if not 200 <= status < 300 or not data:
            raise DoorbellError(f"Snapshot HTTP {status}")
        return data

    async def access_code_capabilities(self):
        """Read-only probe for DS-KV6124 AccessControl UserInfo/PIN capabilities."""
        return await self.request("GET", "/ISAPI/AccessControl/UserInfo/capabilities?format=json")

    async def list_access_users(self, max_results=30):
        """Read-only query of AccessControl users (PINs may be omitted/masked by firmware)."""
        body = (
            '{"UserInfoSearchCond":{"searchID":"1","searchResultPosition":0,'
            f'"maxResults":{max(1, min(100, int(max_results)))}}}}}'
        )
        return await self.request(
            "POST",
            "/ISAPI/AccessControl/UserInfo/Search?format=json",
            body=body,
            content_type="application/json",
        )

    async def add_access_user(
        self,
        employee_no,
        name,
        pin,
        door_right="1,2",
        begin_time="2026-01-01T00:00:00",
        end_time="2036-12-31T23:59:59",
        valid_enabled=True,
        right_plan=None,
    ):
        import json

        if right_plan is None:
            # DS-KV6124 uses empty RightPlan for all-day permanent access (matches R01/R02).
            if valid_enabled:
                right_plan = [
                    {"doorNo": int(d.strip()), "planTemplateNo": "1"}
                    for d in str(door_right).split(",")
                    if d.strip().isdigit()
                ]
            else:
                right_plan = []
        payload = {
            "UserInfo": {
                "employeeNo": str(employee_no),
                "name": str(name),
                "userType": "normal",
                "Valid": {
                    "enable": bool(valid_enabled),
                    "beginTime": str(begin_time),
                    "endTime": str(end_time),
                    "timeType": "local",
                },
                "localPassword": str(pin),
                "doorRight": str(door_right),
                "RightPlan": right_plan,
                "localUIRight": False,
            }
        }
        return await self.request(
            "POST",
            "/ISAPI/AccessControl/UserInfo/Record?format=json",
            body=json.dumps(payload),
            content_type="application/json",
        )

    async def modify_access_user(self, user_info_dict):
        import json

        return await self.request(
            "PUT",
            "/ISAPI/AccessControl/UserInfo/Modify?format=json",
            body=json.dumps({"UserInfo": user_info_dict}),
            content_type="application/json",
        )

    async def delete_access_user(self, employee_no):
        import json

        payload = {
            "UserInfoDelCond": {
                "EmployeeNoList": [{"employeeNo": str(employee_no)}]
            }
        }
        return await self.request(
            "PUT",
            "/ISAPI/AccessControl/UserInfo/Delete?format=json",
            body=json.dumps(payload),
            content_type="application/json",
        )

    async def call_signal(self, command):
        await self.request("PUT", "/ISAPI/VideoIntercom/callSignal?format=json",
                           '{"CallSignal":{"cmdType":"%s"}}' % command, "application/json")

    async def open_relay(self, number):
        if number not in (1, 2):
            raise ValueError(f"invalid relay number: {number}")
        await self.request(
            "PUT",
            f"/ISAPI/AccessControl/RemoteControl/door/{number}",
            "<RemoteControlDoor><cmd>open</cmd></RemoteControlDoor>",
            "application/xml",
        )

    async def close_two_way_audio(self, channel="1"):
        await self.request("PUT", f"/ISAPI/System/TwoWayAudio/channels/{channel}/close")

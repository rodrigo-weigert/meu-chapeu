import httpx
import json
from urllib.parse import urlencode

from config import config
from typing import Dict, Any, Tuple
from logs import logger as base_logger

logger = base_logger.bind(context="HttpClient")


_headers = {"Authorization": f"Bot {config.api_token}"}
_api_url = f"{config.api_url}/{config.api_version}"
_aclient = httpx.AsyncClient(headers=_headers)
_client = httpx.Client(headers=_headers)


def get_gateway_url() -> str:
    base_url = _get("/gateway")["url"]
    params = {"v": config.api_version, "encoding": "json"}
    return f"{base_url}?/{urlencode(params)}"


def create_slash_command(params: Dict[str, Any]) -> Dict[str, Any]:
    logger.log("OUT", f"Creating command {json.dumps(params)}")
    resp = _post(f"/applications/{config.application_id}/commands", body=params).json()
    logger.log("IN", f"Command creation response: {resp}")
    return resp


async def get_user_voice_channel(guild_id: str, user_id: str) -> str | None:
    resp = await _aget(f"/guilds/{guild_id}/voice-states/{user_id}")
    return resp.get("channel_id")


async def edit_original_response(id: str, token: str, data: Dict[str, Any]) -> bool:
    url = f"{_api_url}/webhooks/{config.application_id}/{token}/messages/@original"

    logger.log("OUT", f"EDITING ORIGINAL RESPONSE FOR INTERACTION {id}")
    try:
        resp = await _aclient.patch(url, json=data, timeout=3.0)
    except httpx.RequestError:
        logger.warning(f"INTERACTION {id} EDIT REQUEST FAILED")
        return False

    if not resp.is_success:
        logger.warning(f"INTERACTION {id} EDIT ERROR, STATUS {resp.status_code}")
        return False

    logger.log("IN", f"INTERACTION {id} EDIT SUCCESSFUL, STATUS {resp.status_code}")
    return True


async def respond_interaction(id: str, token: str, response: Dict[str, Any]) -> bool:
    respond_url = f"/interactions/{id}/{token}/callback"

    logger.log("OUT", f"RESPONDING INTERACTION {id}")

    try:
        resp = await _apost(respond_url, response)
    except httpx.TimeoutException as e:
        logger.warning(f"INTERACTION {id} RESPONSE TIMEOUT: {e}")
        return False

    success = resp.status_code >= 200 and resp.status_code < 300
    if success:
        logger.log("IN", f"INTERACTION {id} RESPONSE SUCCESSFUL, STATUS {resp.status_code}")
    else:
        logger.warning(f"INTERACTION {id} RESPONSE ERROR, STATUS {resp.status_code}, BODY: {resp.json()}")

    return success


async def followup_interaction(id: str, token: str, followup: Dict[str, Any], txt_attachment: Tuple[str, str] | None = None) -> bool:
    followup_url = f"/webhooks/{config.application_id}/{token}"

    logger.log("OUT", f"FOLLOWING UP INTERACTION {id}")

    try:
        if txt_attachment is None:
            resp = await _apost(followup_url, followup)
        else:
            filename, txtbytes = txt_attachment
            files = {"payload_json": (None, json.dumps(followup), "application/json"),
                     "files[0]": (filename, txtbytes, "text/plain")}
            resp = await _aclient.post(f"{_api_url}{followup_url}", files=files)
    except httpx.TimeoutException as e:
        logger.warning(f"INTERACTION {id} FOLLOWUP TIMEOUT: {e}")
        return False

    success = resp.status_code >= 200 and resp.status_code < 300
    if success:
        logger.log("IN", f"INTERACTION {id} FOLLOWUP SUCCESSFUL, STATUS {resp.status_code}")
    else:
        logger.warning(f"INTERACTION {id} FOLLOWUP ERROR, STATUS {resp.status_code}, BODY: {resp.json()}")

    return success


def _get(path: str) -> Dict[str, Any]:
    return _client.get(f"{_api_url}{path}").json()


def _post(path: str, body: Dict[str, Any]) -> httpx.Response:
    return _client.post(f"{_api_url}{path}", json=body)


async def _aget(path: str) -> Dict[str, Any]:
    return (await _aclient.get(f"{_api_url}{path}")).json()


async def _apost(path: str, body: Dict[str, Any], timeout: float = 3.0) -> httpx.Response:
    return await _aclient.post(f"{_api_url}{path}", json=body, timeout=timeout)

import asyncio
import http_client
import media_fetcher
import interactions
import traceback

from interactions import InteractionFlag, TextComponent, ThumbnailComponent, SectionComponent
from client import UserInteraction, UserInteractionHandler, VoiceService
from voice_client import VoiceClient
from media_file import MediaFile
from logs import logger as base_logger
from typing import Dict, Any, NamedTuple


class _QueueItem(NamedTuple):
    media_file: MediaFile
    interaction: UserInteraction
    download_task: asyncio.Task
    edit_task: asyncio.Task | None


class _MusicSession:
    _media_queue: asyncio.Queue
    _vc: VoiceClient
    _closed: bool
    _task: asyncio.Task

    def __init__(self, voice_client: VoiceClient) -> None:
        self._media_queue = asyncio.Queue()
        self._vc = voice_client
        self._closed = False
        self._task = asyncio.create_task(self._start())

        self._logger = base_logger.bind(context=f"MusicSession:{voice_client.guild_id}")

    def close(self) -> None:
        self._closed = True
        self._task.cancel()

    @property
    def channel_id(self) -> str:
        return self._vc.channel_id

    def add_to_queue(self, media_file: MediaFile, interaction: UserInteraction, deferred: bool = False) -> None:
        self._ensure_not_closed()

        response = build_media_response(media_file, interaction.user_id)
        edit_task = None
        if deferred:
            edit_task = asyncio.create_task(interaction.edit_original_response(response["data"]))
        else:
            asyncio.create_task(interaction.respond(response))
        download_task = asyncio.create_task(asyncio.to_thread(media_file.download))

        self._logger.info(f"Adding media {media_file.title} from interaction {interaction.id} to the queue and starting download")
        self._media_queue.put_nowait(_QueueItem(media_file, interaction, download_task, edit_task))

    def skip_current(self) -> bool:
        self._ensure_not_closed()

        skipped = self._vc.skip_current_audio()
        if skipped:
            self._logger.info("Skipped current media")
        else:
            self._logger.info("Nothing to skip")
        return skipped

    async def _start(self) -> None:
        self._logger.info("Starting music session")
        await self._session_loop()

    def _ensure_not_closed(self) -> None:
        if self._closed:
            raise Exception("Music session is closed")

    async def _session_loop(self) -> None:
        try:
            while not self._vc.closed:
                self._logger.info("Waiting for next media")
                media_file, interaction, download_task, edit_task = await self._media_queue.get()

                try:
                    self._logger.info(f"Waiting for download of {media_file}")
                    await download_task

                    self._logger.info(f"Now playing {media_file}")
                    await self._vc.play_audio(media_file.opus_packets())
                except media_fetcher.MediaFetchError:
                    self._logger.exception(f"Failed to fetch {media_file}. Skipping.")
                    # Don't let a fast failure turn a followup into the deferred response.
                    if edit_task is not None and not await edit_task:
                        continue
                    await interaction.followup(interactions.build_string_followup("❌ Download error. Skipped."), ("traceback.py", traceback.format_exc()))  # .py ext enables syntax highlighting
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if edit_task is not None and not await edit_task:
                        self._logger.exception("Playback failed after the original response could not be edited")
                        continue
                    await interaction.followup(interactions.build_string_followup("❌ Error. Skipped."), ("traceback.py", traceback.format_exc()))

        except asyncio.CancelledError:
            pass
        self._logger.info("Session closed")
        self._closed = True


def build_string_response(message: str) -> Dict[str, Any]:
    return interactions.build_string_response(message, InteractionFlag.SUPPRESS_EMBEDS)


def build_error_response(message: str) -> Dict[str, Any]:
    return interactions.build_string_response(message, InteractionFlag.EPHEMERAL)


def build_media_response(media: MediaFile, user_id: str) -> Dict[str, Any]:
    components: list[interactions.Component] = [
           TextComponent(f"### [{media.title}]({media.link})"),
           TextComponent(f"Duration: {media.duration_str()}\n\n"),
           TextComponent(f"-# {media.source} · Requested by <@{user_id}>")]
    if media.thumbnail:
        components = [SectionComponent(components, accessory=ThumbnailComponent(media.thumbnail))]
    response = interactions.build_component_response(components, InteractionFlag.SUPPRESS_EMBEDS | InteractionFlag.IS_COMPONENTS_V2)
    response["data"]["allowed_mentions"] = {"parse": []}
    return response


MAX_MEDIA_DURATION_MINUTES = 120

CHANNEL_NOT_FOUND_RESPONSE = build_error_response("You need to be in a channel I can join or have already joined, in the same server you called me.")
WRONG_CHANNEL_RESPONSE = build_error_response("You need to be in the same channel I'm currently connected to")
MEDIA_NOT_FOUND_RESPONSE = build_error_response("Could not find a playable track. Check the link or try another search.")
NOTHING_TO_SKIP_RESPONSE = build_error_response("Nothing to skip")
NO_SESSION_RESPONSE = build_error_response("I'm not connected in this server")
MEDIA_DURATION_TOO_LONG_RESPONSE = build_error_response(f"Media duration should be less than {MAX_MEDIA_DURATION_MINUTES} minutes")
SKIP_SUCCESSFUL_RESPONSE = build_string_response("Skipped")


class MusicPlayerBot(UserInteractionHandler):
    _sessions: Dict[str, _MusicSession]

    def __init__(self):
        self._sessions = {}

    async def handle_interaction(self, interaction: UserInteraction, voice_service: VoiceService) -> None:
        match interaction.name:
            case "play":
                await self._handle_play(interaction, voice_service)
            case "skip":
                await self._handle_skip(interaction)

    def _remove_session(self, guild_id: str) -> None:
        session = self._sessions.pop(guild_id)
        session.close()

    async def _create_session(self, guild_id: str, channel_id: str, voice_service: VoiceService) -> _MusicSession:
        voice_client = await voice_service.join_voice_channel(guild_id, channel_id, lambda: self._remove_session(guild_id))
        session = _MusicSession(voice_client)
        self._sessions[guild_id] = session
        return session

    async def _handle_play(self, interaction: UserInteraction, voice_service: VoiceService) -> None:
        guild_id = interaction.guild_id
        query = interaction.options["query"]
        # Keep YouTube lookups parallel, but check voice access before contacting arbitrary sites.
        media_task = None if media_fetcher.is_external_query(query) else asyncio.create_task(
            media_fetcher.fetch_media_for_query(query))

        channel_id = await http_client.get_user_voice_channel(guild_id, interaction.user_id)

        session = self._sessions.get(guild_id)
        if channel_id is None or (session is not None and session.channel_id != channel_id):
            if media_task is not None:
                media_task.cancel()
            await interaction.respond(CHANNEL_NOT_FOUND_RESPONSE if channel_id is None else WRONG_CHANNEL_RESPONSE)
            return

        deferred = False
        if media_task is None:
            media_task = asyncio.create_task(media_fetcher.fetch_media_for_query(query))
            deferred = await interaction.respond({"type": interactions.InteractionType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE})

        if session is None:
            session = await self._create_session(guild_id, channel_id, voice_service)

        media = await media_task
        if media is None:
            error = MEDIA_NOT_FOUND_RESPONSE
        elif media.duration > MAX_MEDIA_DURATION_MINUTES * 60:
            error = MEDIA_DURATION_TOO_LONG_RESPONSE
        else:
            session.add_to_queue(media, interaction, deferred)
            return

        if deferred:
            await interaction.edit_original_response({"content": error["data"]["content"]})
        else:
            await interaction.respond(error)

    async def _handle_skip(self, interaction: UserInteraction) -> None:
        session = self._sessions.get(interaction.guild_id)

        if session is None:
            await interaction.respond(NO_SESSION_RESPONSE)
            return
        elif session.channel_id != await http_client.get_user_voice_channel(interaction.guild_id, interaction.user_id):
            await interaction.respond(WRONG_CHANNEL_RESPONSE)
            return

        if session.skip_current():
            await interaction.respond(SKIP_SUCCESSFUL_RESPONSE)
        else:
            await interaction.respond(NOTHING_TO_SKIP_RESPONSE)

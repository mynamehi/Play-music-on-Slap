from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import secrets
import struct
import threading
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import sounddevice as sd


SAMPLE_RATE = 44_100
CHANNELS = 1
SAMPLE_WIDTH = 2
INPUT_BLOCK_SIZE = 2_048
SLAP_THRESHOLD = 12_000
SLAP_RMS_THRESHOLD = 1_500
SLAP_CREST_FACTOR_MIN = 4.0
SLAP_ZERO_CROSSING_RATE_MIN = 0.08
DOUBLE_SLAP_WINDOW_SECONDS = 0.5
MIN_SLAP_INTERVAL_SECONDS = 0.12
SLAP_COOLDOWN_SECONDS = 0.8

SPOTIFY_ACCOUNTS_BASE_URL = "https://accounts.spotify.com"
SPOTIFY_API_BASE_URL = "https://api.spotify.com/v1"
SPOTIFY_REDIRECT_URI = "http://127.0.0.1:8787/callback"
SPOTIFY_SCOPES = [
    "user-library-read",
    "user-modify-playback-state",
    "user-read-playback-state",
]
LOCAL_CONFIG_PATH = Path("local_config.json")
TOKEN_CACHE_PATH = Path(".spotify_token_cache.json")
PLAYBACK_DEVICE_WAIT_SECONDS = 20
PLAYBACK_RETRY_COUNT = 3


class SpotifyApiError(RuntimeError):
    pass


@dataclass
class SpotifyTrack:
    uri: str
    name: str
    artist: str

    @property
    def label(self) -> str:
        return f"{self.name} / {self.artist}"


def load_local_config() -> dict[str, object]:
    if not LOCAL_CONFIG_PATH.exists():
        raise RuntimeError(
            "local_config.json が見つかりません。"
            " local_config.example.json をコピーして作成してください。"
        )

    try:
        return json.loads(LOCAL_CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise RuntimeError("local_config.json の JSON 形式が不正です。") from error


def get_spotify_client_id(config: dict[str, object]) -> str:
    spotify = config.get("spotify")
    if not isinstance(spotify, dict):
        raise RuntimeError("local_config.json に spotify 設定がありません。")

    client_id = str(spotify.get("client_id", "")).strip()
    if not client_id:
        raise RuntimeError(
            "local_config.json の spotify.client_id が空です。"
            " Spotify Developer Dashboard の Client ID を設定してください。"
        )

    return client_id


class SpotifyAuthCallbackHandler(BaseHTTPRequestHandler):
    auth_code: str | None = None
    auth_state: str | None = None
    server_error: str | None = None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/callback":
            self.send_error(404)
            return

        params = parse_qs(parsed.query)
        SpotifyAuthCallbackHandler.auth_code = params.get("code", [None])[0]
        SpotifyAuthCallbackHandler.auth_state = params.get("state", [None])[0]
        SpotifyAuthCallbackHandler.server_error = params.get("error", [None])[0]

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            (
                "<html><body><h1>Spotify authentication completed.</h1>"
                "<p>このタブは閉じて大丈夫です。</p></body></html>"
            ).encode("utf-8")
        )

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class SpotifyAuthManager:
    def __init__(self, client_id: str, redirect_uri: str = SPOTIFY_REDIRECT_URI) -> None:
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.scope = " ".join(SPOTIFY_SCOPES)

    def get_access_token(self) -> str:
        token_data = self._load_cached_token()
        if token_data and not self._is_expired(token_data):
            return str(token_data["access_token"])

        if token_data and token_data.get("refresh_token"):
            refreshed = self._refresh_token(str(token_data["refresh_token"]))
            self._save_cached_token(refreshed)
            return str(refreshed["access_token"])

        token_data = self._run_pkce_flow()
        self._save_cached_token(token_data)
        return str(token_data["access_token"])

    def _run_pkce_flow(self) -> dict[str, object]:
        state = secrets.token_urlsafe(16)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = self._build_code_challenge(code_verifier)
        self._reset_callback_state()

        server = HTTPServer(("127.0.0.1", 8787), SpotifyAuthCallbackHandler)
        server_thread = threading.Thread(target=server.handle_request, daemon=True)
        server_thread.start()

        auth_url = f"{SPOTIFY_ACCOUNTS_BASE_URL}/authorize?{urlencode(self._build_auth_params(state, code_challenge))}"
        print("Spotify の認証画面を開きます。ブラウザで許可してください。")
        webbrowser.open(auth_url)

        server_thread.join(timeout=120)
        server.server_close()

        self._validate_callback_state(expected_state=state)
        token_request_body = urlencode(
            {
                "client_id": self.client_id,
                "grant_type": "authorization_code",
                "code": SpotifyAuthCallbackHandler.auth_code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": code_verifier,
            }
        ).encode("utf-8")
        return self._token_request(token_request_body)

    def _build_auth_params(self, state: str, code_challenge: str) -> dict[str, str]:
        return {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
        }

    def _reset_callback_state(self) -> None:
        SpotifyAuthCallbackHandler.auth_code = None
        SpotifyAuthCallbackHandler.auth_state = None
        SpotifyAuthCallbackHandler.server_error = None

    def _validate_callback_state(self, expected_state: str) -> None:
        if SpotifyAuthCallbackHandler.server_error:
            raise SpotifyApiError(
                f"Spotify 認証でエラーが返されました: {SpotifyAuthCallbackHandler.server_error}"
            )
        if SpotifyAuthCallbackHandler.auth_state != expected_state:
            raise SpotifyApiError("Spotify 認証の state 検証に失敗しました。")
        if not SpotifyAuthCallbackHandler.auth_code:
            raise SpotifyApiError("Spotify の認証コードを取得できませんでした。")

    def _refresh_token(self, refresh_token: str) -> dict[str, object]:
        body = urlencode(
            {
                "client_id": self.client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
        ).encode("utf-8")
        refreshed = self._token_request(body)
        if "refresh_token" not in refreshed:
            refreshed["refresh_token"] = refresh_token
        return refreshed

    def _token_request(self, body: bytes) -> dict[str, object]:
        request = Request(
            f"{SPOTIFY_ACCOUNTS_BASE_URL}/api/token",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="ignore")
            raise SpotifyApiError(f"Spotify token request failed: {detail}") from error
        except URLError as error:
            raise SpotifyApiError(f"Spotify token request failed: {error}") from error

        payload["expires_at"] = time.time() + int(payload["expires_in"]) - 30
        return payload

    def _load_cached_token(self) -> dict[str, object] | None:
        if not TOKEN_CACHE_PATH.exists():
            return None
        try:
            return json.loads(TOKEN_CACHE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None

    def _save_cached_token(self, token_data: dict[str, object]) -> None:
        TOKEN_CACHE_PATH.write_text(
            json.dumps(token_data, ensure_ascii=True, indent=2),
            encoding="utf-8",
        )

    def _is_expired(self, token_data: dict[str, object]) -> bool:
        return float(token_data.get("expires_at", 0)) <= time.time()

    def _build_code_challenge(self, code_verifier: str) -> str:
        digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("utf-8")


class SpotifyClient:
    def __init__(self, auth_manager: SpotifyAuthManager) -> None:
        self.auth_manager = auth_manager

    def play_random_saved_track(self) -> str:
        self._launch_spotify_desktop()
        device = self._ensure_playback_device()
        print(
            "Spotify device found: "
            f"{device.get('name', 'Unknown')} / {device.get('type', 'unknown')} / "
            f"active={device.get('is_active')} / volume={device.get('volume_percent')}"
        )

        track = self._choose_random_saved_track()
        self._start_playback(device_id=str(device["id"]), track=track)
        return track.label

    def _choose_random_saved_track(self) -> SpotifyTrack:
        response = self._api_request("GET", "/me/tracks?limit=50")
        items = response.get("items", [])
        candidates: list[SpotifyTrack] = []

        for item in items:
            if not isinstance(item, dict):
                continue
            track = item.get("track")
            if not isinstance(track, dict):
                continue

            uri = track.get("uri")
            name = track.get("name")
            artists = track.get("artists")
            if not uri or not name or not isinstance(artists, list) or not artists:
                continue

            first_artist = artists[0]
            artist_name = "Unknown Artist"
            if isinstance(first_artist, dict):
                artist_name = str(first_artist.get("name", artist_name))

            candidates.append(
                SpotifyTrack(
                    uri=str(uri),
                    name=str(name),
                    artist=artist_name,
                )
            )

        if not candidates:
            raise SpotifyApiError("Spotify のお気に入り曲が見つかりませんでした。")
        return random.choice(candidates)

    def _ensure_playback_device(self) -> dict[str, object]:
        deadline = time.time() + PLAYBACK_DEVICE_WAIT_SECONDS
        while time.time() < deadline:
            devices_response = self._api_request("GET", "/me/player/devices")
            devices = devices_response.get("devices", [])
            if not isinstance(devices, list):
                devices = []

            available_devices = [
                device for device in devices if isinstance(device, dict) and not device.get("is_restricted")
            ]
            for device in available_devices:
                if str(device.get("type", "")).lower() == "computer" and device.get("id"):
                    return device
            for device in available_devices:
                if device.get("id"):
                    return device

            time.sleep(1.0)

        raise SpotifyApiError(
            "Spotify の再生デバイスが見つかりませんでした。"
            " PC の Spotify アプリを起動してログイン状態を確認してください。"
        )

    def _start_playback(self, device_id: str, track: SpotifyTrack) -> None:
        self._api_request("PUT", "/me/player", {"device_ids": [device_id], "play": True})
        time.sleep(1.0)

        for attempt in range(1, PLAYBACK_RETRY_COUNT + 1):
            self._api_request(
                "PUT",
                f"/me/player/play?{urlencode({'device_id': device_id})}",
                {"uris": [track.uri]},
            )
            time.sleep(1.0)

            if self._is_expected_playback(device_id=device_id, track_uri=track.uri):
                return

            print(f"Spotify playback retry {attempt}/{PLAYBACK_RETRY_COUNT}")

        raise SpotifyApiError(
            "Spotify アプリは起動しましたが、再生開始を確認できませんでした。"
            " Spotify Premium、アプリのログイン状態、音量ミュートを確認してください。"
        )

    def _is_expected_playback(self, device_id: str, track_uri: str) -> bool:
        playback_state = self._api_request("GET", "/me/player")
        current_device = playback_state.get("device")
        current_item = playback_state.get("item")
        is_playing = bool(playback_state.get("is_playing"))

        if not isinstance(current_device, dict) or not isinstance(current_item, dict):
            return False

        return (
            current_device.get("id") == device_id
            and current_item.get("uri") == track_uri
            and is_playing
        )

    def _launch_spotify_desktop(self) -> None:
        try:
            os.startfile("spotify:")  # type: ignore[attr-defined]
            time.sleep(2.0)
        except OSError:
            print("Spotify アプリの自動起動に失敗しました。手動で起動してください。")

    def _api_request(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
    ) -> dict[str, object]:
        token = self.auth_manager.get_access_token()
        payload = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            f"{SPOTIFY_API_BASE_URL}{path}",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method=method,
        )

        try:
            with urlopen(request, timeout=30) as response:
                raw = response.read()
                return {} if not raw else json.loads(raw.decode("utf-8"))
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="ignore")
            if error.code == 403:
                raise SpotifyApiError(
                    "Spotify の再生制御に失敗しました。"
                    " Player API は通常 Premium アカウントが必要です。"
                ) from error
            raise SpotifyApiError(f"Spotify API request failed: {detail}") from error
        except URLError as error:
            raise SpotifyApiError(f"Spotify API request failed: {error}") from error


class SlapDetector:
    def __init__(self, on_detected: Callable[[int], None]) -> None:
        self.on_detected = on_detected
        self.last_triggered_at = 0.0
        self.slap_count = 0
        self.sequence_peak = 0
        self.sequence_started_at = 0.0
        self.last_peak_above_threshold_at = 0.0

    def process_audio(self, indata: bytes, frames: int, time_info: object, status: object) -> None:
        del frames, time_info
        if status:
            print(f"audio status: {status}")

        now = time.time()
        self._finalize_sequence_if_needed(now)

        peak, rms, zero_crossing_rate = self._get_audio_features(indata)
        if not self._is_slap_like_sound(peak, rms, zero_crossing_rate):
            return
        if now - self.last_peak_above_threshold_at < MIN_SLAP_INTERVAL_SECONDS:
            return
        if now - self.last_triggered_at < SLAP_COOLDOWN_SECONDS:
            self.last_peak_above_threshold_at = now
            self._reset_sequence()
            return

        if self.slap_count == 0 or now - self.sequence_started_at > DOUBLE_SLAP_WINDOW_SECONDS:
            self.sequence_started_at = now
            self.slap_count = 1
            self.sequence_peak = peak
        else:
            self.slap_count += 1
            self.sequence_peak = max(self.sequence_peak, peak)

        self.last_peak_above_threshold_at = now

    def _finalize_sequence_if_needed(self, now: float) -> None:
        if self.slap_count == 0:
            return
        if now - self.sequence_started_at < DOUBLE_SLAP_WINDOW_SECONDS:
            return

        if self.slap_count >= 2 and now - self.last_triggered_at >= SLAP_COOLDOWN_SECONDS:
            self.last_triggered_at = now
            self.on_detected(self.sequence_peak)

        self._reset_sequence()

    def _reset_sequence(self) -> None:
        self.slap_count = 0
        self.sequence_peak = 0
        self.sequence_started_at = 0.0

    def _get_audio_features(self, audio_bytes: bytes) -> tuple[int, float, float]:
        sample_count = len(audio_bytes) // SAMPLE_WIDTH
        if sample_count == 0:
            return 0, 0.0, 0.0

        samples = struct.unpack(f"<{sample_count}h", audio_bytes)
        absolute_samples = [abs(sample) for sample in samples]
        peak = max(absolute_samples)
        rms = (sum(sample * sample for sample in samples) / sample_count) ** 0.5

        zero_crossings = 0
        for previous, current in zip(samples, samples[1:]):
            if (previous < 0 <= current) or (previous > 0 >= current):
                zero_crossings += 1

        zero_crossing_rate = zero_crossings / max(1, sample_count - 1)
        return peak, rms, zero_crossing_rate

    def _is_slap_like_sound(self, peak: int, rms: float, zero_crossing_rate: float) -> bool:
        if peak < SLAP_THRESHOLD:
            return False
        if rms < SLAP_RMS_THRESHOLD:
            return False

        crest_factor = peak / max(rms, 1.0)
        if crest_factor < SLAP_CREST_FACTOR_MIN:
            return False
        if zero_crossing_rate < SLAP_ZERO_CROSSING_RATE_MIN:
            return False

        return True


class SlapSpotifyController:
    def __init__(self, spotify_client: SpotifyClient) -> None:
        self.spotify_client = spotify_client

    def on_slap(self, peak: int) -> None:
        print(f"slap detected (peak={peak}) -> Spotify を起動します")
        track_label = self.spotify_client.play_random_saved_track()
        print(f"Spotify playback started: {track_label}")


def print_startup_message() -> None:
    print("Slap Music Prototype")
    print("マイク入力を監視しています。0.5秒以内に2回以上スラップすると Spotify を再生します。")
    print("終了するには Ctrl+C を押してください。")
    print(
        f"threshold={SLAP_THRESHOLD}, double_window={DOUBLE_SLAP_WINDOW_SECONDS}s, "
        f"rms_threshold={SLAP_RMS_THRESHOLD}, crest_min={SLAP_CREST_FACTOR_MIN}, "
        f"zcr_min={SLAP_ZERO_CROSSING_RATE_MIN}, min_interval={MIN_SLAP_INTERVAL_SECONDS}s, "
        f"cooldown={SLAP_COOLDOWN_SECONDS}s"
    )


def main() -> None:
    config = load_local_config()
    client_id = get_spotify_client_id(config)

    print_startup_message()

    spotify_auth = SpotifyAuthManager(client_id=client_id)
    spotify_client = SpotifyClient(auth_manager=spotify_auth)
    controller = SlapSpotifyController(spotify_client)
    detector = SlapDetector(controller.on_slap)

    with sd.RawInputStream(
        samplerate=SAMPLE_RATE,
        blocksize=INPUT_BLOCK_SIZE,
        channels=CHANNELS,
        dtype="int16",
        callback=detector.process_audio,
    ):
        while True:
            time.sleep(0.2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n終了します。")
    except SpotifyApiError as error:
        print(f"Spotify error: {error}")
    except RuntimeError as error:
        print(error)

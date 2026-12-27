"""Backblaze B2 backup storage using the B2 Native API."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from .models import BackendError, ValidationError

B2_AUTHORIZE_URL = "https://api.backblazeb2.com/b2api/v3/b2_authorize_account"
MAX_CLOUD_ARCHIVE_BYTES = 250 * 1024 * 1024
KEYRING_SERVICE = "Csaladfa-Backblaze-B2"


def _fsync_directory(directory: Path) -> None:
    """Persist directory-entry updates on POSIX; Windows has no portable equivalent."""
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


_BUCKET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{4,48}[A-Za-z0-9]$")


def _keyring_module() -> Any:
    try:
        import keyring

        backend = keyring.get_keyring()
        if getattr(backend, "priority", 0) <= 0:
            raise RuntimeError("No secure keyring backend is available.")

        def reject_plaintext(candidate: Any, seen: set[int]) -> None:
            if id(candidate) in seen:
                return
            seen.add(id(candidate))
            backend_type = type(candidate)
            if (
                backend_type.__name__ == "PlaintextKeyring"
                or backend_type.__module__.startswith("keyrings.alt.file")
                and "plaintext" in backend_type.__name__.lower()
            ):
                raise RuntimeError("Plaintext credential storage is not permitted.")
            for child in getattr(candidate, "backends", ()):
                reject_plaintext(child, seen)

        reject_plaintext(backend, set())
        return keyring
    except Exception as exc:
        raise ValidationError(
            "A B2-kulcs biztonságos tárolásához nem érhető el az operációs rendszer hitelesítőadat-tára.",
            code="B2_KEYRING_UNAVAILABLE",
            hint="Telepítsd és indítsd el az operációs rendszer hitelesítőadat-kezelőjét, majd próbáld újra.",
        ) from exc


def _safe_b2_error(exc: Exception) -> BackendError:
    if isinstance(exc, HTTPError) and exc.code in (401, 403):
        return ValidationError(
            "A Backblaze B2 elutasította a hozzáférést.",
            code="B2_AUTH_FAILED",
            hint="Ellenőrizd az alkalmazáskulcsot, a tárhely nevét és a szükséges jogosultságokat.",
        )
    return BackendError(
        "A Backblaze B2 szolgáltatás nem érhető el vagy hibát jelzett.",
        code="B2_REQUEST_FAILED",
        status_code=502,
        hint="Ellenőrizd az internetkapcsolatot és a B2-fiók állapotát, majd próbáld újra.",
    )


class BackblazeB2Client:
    def __init__(self, *, key_id: str, application_key: str, bucket_name: str) -> None:
        self.key_id = key_id
        self.application_key = application_key
        self.bucket_name = bucket_name
        self.api_url = ""
        self.download_url = ""
        self.authorization_token = ""
        self.bucket_id = ""
        self.capabilities: set[str] = set()

    def _open(self, request: Request) -> Any:
        try:
            return urlopen(request, timeout=60)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise _safe_b2_error(exc) from exc

    @staticmethod
    def _read_json(response: Any) -> dict[str, Any]:
        try:
            payload = json.loads(response.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
            raise BackendError(
                "A Backblaze B2 érvénytelen választ adott.",
                code="B2_INVALID_RESPONSE",
                status_code=502,
            ) from exc
        if not isinstance(payload, dict):
            raise BackendError(
                "A Backblaze B2 érvénytelen választ adott.",
                code="B2_INVALID_RESPONSE",
                status_code=502,
            )
        return payload

    def _authorize(self) -> None:
        authorization = base64.b64encode(
            f"{self.key_id}:{self.application_key}".encode("utf-8")
        ).decode("ascii")
        request = Request(
            B2_AUTHORIZE_URL,
            headers={"Authorization": f"Basic {authorization}"},
        )
        with self._open(request) as response:
            payload = self._read_json(response)

        api_info = payload.get("apiInfo")
        storage_api = api_info.get("storageApi") if isinstance(api_info, dict) else None
        allowed = storage_api if isinstance(storage_api, dict) else None
        if not isinstance(allowed, dict):
            raise ValidationError(
                "A B2-alkalmazáskulcs nem tartozik egyetlen engedélyezett tárhelyhez sem.",
                code="B2_BUCKET_SCOPE_REQUIRED",
                hint="Hozz létre egy, kizárólag a családfa tárhelyére korlátozott alkalmazáskulcsot.",
            )
        authorized_bucket_name = str(allowed.get("bucketName") or "")
        if authorized_bucket_name.casefold() != self.bucket_name.casefold() or not allowed.get("bucketId"):
            raise ValidationError(
                "A megadott B2-tárhely nem egyezik az alkalmazáskulcshoz engedélyezett tárhellyel.",
                code="B2_BUCKET_MISMATCH",
            )

        self.capabilities = set(allowed.get("capabilities") or [])
        required_capabilities = {"listFiles", "readFiles", "writeFiles"}
        missing = required_capabilities - self.capabilities
        if missing:
            raise ValidationError(
                "A B2-alkalmazáskulcs nem rendelkezik a mentéshez és megnyitáshoz szükséges jogosultságokkal.",
                code="B2_INSUFFICIENT_CAPABILITIES",
                hint="Engedélyezd a listFiles, readFiles és writeFiles jogosultságokat.",
            )

        self.api_url = str(allowed.get("apiUrl") or "").rstrip("/")
        self.download_url = str(allowed.get("downloadUrl") or "").rstrip("/")
        self.authorization_token = str(payload.get("authorizationToken") or "")
        self.bucket_id = str(allowed["bucketId"])
        if (
            not self.authorization_token
            or not self.bucket_id
            or any(
                urlsplit(url).scheme != "https" or not urlsplit(url).netloc
                for url in (self.api_url, self.download_url)
            )
        ):
            raise BackendError(
                "A Backblaze B2 hiányos kapcsolati adatokat adott.",
                code="B2_INVALID_RESPONSE",
                status_code=502,
            )

    def _post_json(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = Request(
            f"{self.api_url}/b2api/v3/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": self.authorization_token,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with self._open(request) as response:
            return self._read_json(response)

    def test_connection(self, prefix: str = "") -> None:
        self._authorize()
        file_prefix = f"{prefix}/" if prefix else ""
        self._post_json(
            "b2_list_file_names",
            {"bucketId": self.bucket_id, "prefix": file_prefix, "maxFileCount": 1},
        )

    def list_backups(self, prefix: str) -> list[dict[str, Any]]:
        self._authorize()
        file_prefix = f"{prefix}/" if prefix else ""
        backups: list[dict[str, Any]] = []
        start_file_name: str | None = None

        while True:
            payload: dict[str, Any] = {
                "bucketId": self.bucket_id,
                "prefix": file_prefix,
                "maxFileCount": 1000,
            }
            if start_file_name:
                payload["startFileName"] = start_file_name
            result = self._post_json("b2_list_file_names", payload)
            for item in result.get("files", []):
                name = item.get("fileName")
                if (
                    isinstance(name, str)
                    and name.startswith(file_prefix)
                    and name.lower().endswith(".ftree")
                    and isinstance(item.get("fileId"), str)
                    and item.get("fileId")
                    and item.get("action") == "upload"
                ):
                    backups.append(
                        {
                            "file_name": name,
                            "file_id": item["fileId"],
                            "bucket_id": self.bucket_id,
                            "size": int(item.get("contentLength") or 0),
                            "uploaded_at": int(item.get("uploadTimestamp") or 0),
                        }
                    )

            next_file_name = result.get("nextFileName")
            if not next_file_name:
                break
            start_file_name = str(next_file_name)

        return sorted(backups, key=lambda backup: backup["uploaded_at"], reverse=True)

    def upload_file(self, file_name: str, file_path: Path) -> dict[str, Any]:
        size = file_path.stat().st_size
        if size > MAX_CLOUD_ARCHIVE_BYTES:
            raise ValidationError(
                "A családfa mentési fájlja nagyobb a B2-mentésben engedélyezett 250 MB-nál.",
                code="B2_ARCHIVE_TOO_LARGE",
            )

        self._authorize()
        upload_info = self._post_json("b2_get_upload_url", {"bucketId": self.bucket_id})
        upload_url = upload_info.get("uploadUrl")
        upload_token = upload_info.get("authorizationToken")
        if (
            not isinstance(upload_url, str)
            or urlsplit(upload_url).scheme != "https"
            or not urlsplit(upload_url).netloc
            or not isinstance(upload_token, str)
        ):
            raise BackendError(
                "A Backblaze B2 nem adott feltöltési címet.",
                code="B2_INVALID_RESPONSE",
                status_code=502,
            )

        data = file_path.read_bytes()
        request = Request(
            upload_url,
            data=data,
            headers={
                "Authorization": upload_token,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
                "X-Bz-File-Name": quote(file_name, safe=""),
                "X-Bz-Content-Sha1": hashlib.sha1(data).hexdigest(),
            },
            method="POST",
        )
        with self._open(request) as response:
            return self._read_json(response)

    def download_file_by_id(
        self, file_id: str, expected_bucket_id: str, expected_file_name: str, target_path: Path
    ) -> None:
        self._authorize()
        if not file_id or self.bucket_id != expected_bucket_id:
            raise ValidationError(
                "A kiválasztott B2-mentés tárhelye időközben megváltozott.",
                code="B2_BACKUP_BUCKET_CHANGED",
            )
        request = Request(
            f"{self.download_url}/b2api/v3/b2_download_file_by_id?fileId={quote(file_id, safe='')}",
            headers={"Authorization": self.authorization_token},
        )
        try:
            response = self._open(request)
            with response, target_path.open("wb") as target:
                response_file_id = response.headers.get("X-Bz-File-Id")
                response_file_name = unquote(response.headers.get("X-Bz-File-Name", ""))
                if response_file_id != file_id or response_file_name != expected_file_name:
                    raise ValidationError(
                        "A B2 által visszaadott fájl nem egyezik a kiválasztott mentéssel.",
                        code="B2_BACKUP_IDENTITY_MISMATCH",
                    )
                declared_size = int(response.headers.get("Content-Length", "0") or 0)
                if declared_size > MAX_CLOUD_ARCHIVE_BYTES:
                    raise ValidationError("A kiválasztott B2-mentés nagyobb a megengedett 250 MB-nál.", code="B2_ARCHIVE_TOO_LARGE")
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_CLOUD_ARCHIVE_BYTES:
                        raise ValidationError("A kiválasztott B2-mentés nagyobb a megengedett 250 MB-nál.", code="B2_ARCHIVE_TOO_LARGE")
                    target.write(chunk)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise _safe_b2_error(exc) from exc

    def download_file(self, file_name: str, target_path: Path) -> None:
        self._authorize()
        encoded_name = "/".join(quote(segment, safe="") for segment in file_name.split("/"))
        encoded_bucket = quote(self.bucket_name, safe="")
        request = Request(
            f"{self.download_url}/file/{encoded_bucket}/{encoded_name}",
            headers={"Authorization": self.authorization_token},
        )

        try:
            response = self._open(request)
            with response, target_path.open("wb") as target:
                declared_size = int(response.headers.get("Content-Length", "0") or 0)
                if declared_size > MAX_CLOUD_ARCHIVE_BYTES:
                    raise ValidationError(
                        "A kiválasztott B2-mentés nagyobb a megengedett 250 MB-nál.",
                        code="B2_ARCHIVE_TOO_LARGE",
                    )
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_CLOUD_ARCHIVE_BYTES:
                        raise ValidationError(
                            "A kiválasztott B2-mentés nagyobb a megengedett 250 MB-nál.",
                            code="B2_ARCHIVE_TOO_LARGE",
                        )
                    target.write(chunk)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise _safe_b2_error(exc) from exc


class BackblazeB2Storage:
    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = workspace_dir
        self.settings_path = workspace_dir / "cloud-storage.json"
        self.pending_secret_path = workspace_dir / "cloud-storage.pending.json"
        self._connection_tested = False
        self._rotation_durability_uncertain = False

    def _keyring_username(self, secret_ref: str | None = None) -> str:
        digest = hashlib.sha256(str(self.workspace_dir.resolve()).encode("utf-8")).hexdigest()
        if not secret_ref or secret_ref == "legacy":
            return f"workspace-{digest}"
        ref_digest = hashlib.sha256(secret_ref.encode("utf-8")).hexdigest()
        return f"workspace-{digest}-secret-{ref_digest}"

    def _get_secret(self, key_id: str, secret_ref: str | None = None) -> str | None:
        if not key_id:
            return None
        keyring = _keyring_module()
        try:
            return keyring.get_password(KEYRING_SERVICE, self._keyring_username(secret_ref))
        except Exception as exc:
            raise ValidationError(
                "Nem sikerült elérni az operációs rendszer hitelesítőadat-tárát.",
                code="B2_KEYRING_UNAVAILABLE",
            ) from exc

    def _set_secret(self, secret_ref: str, value: str) -> None:
        keyring = _keyring_module()
        try:
            keyring.set_password(KEYRING_SERVICE, self._keyring_username(secret_ref), value)
        except Exception as exc:
            raise ValidationError(
                "Nem sikerült biztonságosan elmenteni a B2 alkalmazáskulcsát.",
                code="B2_KEYRING_SAVE_FAILED",
            ) from exc

    def _delete_secret(self, secret_ref: str | None) -> None:
        if not secret_ref:
            return
        keyring = _keyring_module()
        try:
            username = self._keyring_username(secret_ref)
            # Some OS keyrings use PasswordDeleteError for cancelled unlock prompts too.
            if keyring.get_password(KEYRING_SERVICE, username) is None:
                return
            keyring.delete_password(KEYRING_SERVICE, username)
        except Exception as exc:
            raise ValidationError(
                "Nem sikerült eltávolítani a B2 alkalmazáskulcsát az operációs rendszer tárából.",
                code="B2_KEYRING_DELETE_FAILED",
            ) from exc

    def _write_pending_secret_rotation(self, pending: dict[str, Any]) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            dir=str(self.workspace_dir), prefix=".tmp_cloud_pending_", suffix=".json"
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(pending, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.pending_secret_path)
            _fsync_directory(self.workspace_dir)
        except OSError as exc:
            temp_path.unlink(missing_ok=True)
            raise BackendError(
                "Nem sikerült előkészíteni a B2 hitelesítőadat-cseréjét.",
                code="B2_SECRET_ROTATION_PREPARE_FAILED",
                status_code=500,
            ) from exc

    def _cleanup_pending_secret_rotation(self) -> None:
        if self._rotation_durability_uncertain or not self.pending_secret_path.exists():
            return
        try:
            pending = json.loads(self.pending_secret_path.read_text(encoding="utf-8"))
            if not isinstance(pending, dict):
                return
            new_ref = pending.get("new_secret_ref")
            old_ref = pending.get("old_secret_ref")
            if not isinstance(new_ref, str) or not new_ref:
                return
            config = self._read_config()
            current_ref = config.get("secret_ref") or (
                "legacy" if config.get("key_id") else None
            )
            if current_ref != new_ref:
                self._delete_secret(new_ref)
            if old_ref and old_ref != current_ref:
                self._delete_secret(str(old_ref))
            self.pending_secret_path.unlink(missing_ok=True)
            _fsync_directory(self.workspace_dir)
        except Exception:
            # Keep the journal for a later retry; never discard the only cleanup reference.
            return

    def _read_config(self) -> dict[str, Any]:
        if not self.settings_path.exists():
            return {"enabled": False, "bucket_name": "", "prefix": "csaladfa", "key_id": ""}
        try:
            config = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BackendError(
                "A B2-tároló beállításai nem olvashatók.",
                code="B2_SETTINGS_READ_FAILED",
                status_code=500,
            ) from exc
        if not isinstance(config, dict):
            raise BackendError(
                "A B2-tároló beállításai hibás formátumúak.",
                code="B2_SETTINGS_INVALID",
                status_code=500,
            )
        return config

    def _write_config(self, config: dict[str, Any]) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            dir=str(self.workspace_dir), prefix=".tmp_cloud_", suffix=".json"
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(config, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.settings_path)
            try:
                _fsync_directory(self.workspace_dir)
            except OSError:
                # Do not retire the previous key until a restart can establish
                # which settings generation actually survived on disk.
                self._rotation_durability_uncertain = True
                raise
            self._rotation_durability_uncertain = False
        except OSError as exc:
            temp_path.unlink(missing_ok=True)
            raise BackendError(
                "Nem sikerült elmenteni a B2-tároló beállításait.",
                code="B2_SETTINGS_SAVE_FAILED",
                status_code=500,
            ) from exc

    @staticmethod
    def _validate_bucket_name(value: Any) -> str:
        bucket_name = str(value or "").strip()
        if not _BUCKET_NAME_RE.fullmatch(bucket_name):
            raise ValidationError(
                "Adj meg egy érvényes Backblaze B2-tárhelynevet.",
                code="B2_INVALID_BUCKET_NAME",
            )
        return bucket_name

    @staticmethod
    def _validate_prefix(value: Any) -> str:
        prefix = str(value or "csaladfa").strip().strip("/")
        if (
            len(prefix) > 200
            or "\\" in prefix
            or any(part in (".", "..") for part in prefix.split("/"))
        ):
            raise ValidationError(
                "A B2 mentési útvonala érvénytelen.",
                code="B2_INVALID_PREFIX",
            )
        return prefix

    def get_settings(self) -> dict[str, Any]:
        self._cleanup_pending_secret_rotation()
        config = self._read_config()
        key_id = str(config.get("key_id") or "")
        secret_ref = config.get("secret_ref") or ("legacy" if key_id else None)
        has_application_key = bool(self._get_secret(key_id, secret_ref)) if key_id else False
        enabled = bool(config.get("enabled", False))
        return {
            "enabled": enabled,
            "bucket_name": str(config.get("bucket_name") or ""),
            "prefix": str(config.get("prefix") or "csaladfa"),
            "key_id": key_id,
            "application_key_set": has_application_key,
            "configured": bool(config.get("bucket_name") and key_id and has_application_key),
            "connected": self._connection_tested,
            "credential_cleanup_pending": self.pending_secret_path.exists(),
        }

    def _client(self, config: dict[str, Any] | None = None) -> BackblazeB2Client:
        settings = config or self._read_config()
        if not settings.get("enabled"):
            raise ValidationError(
                "A Backblaze B2-mentés nincs bekapcsolva.",
                code="B2_STORAGE_DISABLED",
            )
        key_id = str(settings.get("key_id") or "")
        secret_ref = settings.get("secret_ref") or ("legacy" if key_id else None)
        secret = self._get_secret(key_id, secret_ref)
        if not key_id or not secret:
            raise ValidationError(
                "A Backblaze B2-kapcsolat nincs teljesen beállítva.",
                code="B2_NOT_CONFIGURED",
            )
        bucket_name = self._validate_bucket_name(settings.get("bucket_name"))
        return BackblazeB2Client(
            key_id=key_id,
            application_key=secret,
            bucket_name=bucket_name,
        )

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._cleanup_pending_secret_rotation()
        if self.pending_secret_path.exists():
            raise ValidationError(
                "A korábbi B2-kulcsrotáció helyreállítása még nem fejeződött be; új beállítás nem menthető.",
                code="B2_KEYRING_CLEANUP_FAILED",
            )
        previous = self._read_config()
        enabled = payload.get("enabled", previous.get("enabled", False))
        if not isinstance(enabled, bool):
            raise ValidationError("A B2-kapcsolat beállítása érvénytelen.")

        bucket_name = str(payload.get("bucket_name") or previous.get("bucket_name") or "").strip()
        prefix = self._validate_prefix(payload.get("prefix", previous.get("prefix", "csaladfa")))
        key_id = str(payload.get("key_id") or previous.get("key_id") or "").strip()
        app_key_value = payload.get("application_key", "")
        if not isinstance(app_key_value, str):
            raise ValidationError("A B2 alkalmazáskulcs formátuma érvénytelen.")
        application_key = app_key_value.strip()
        previous_key_id = str(previous.get("key_id") or "")
        previous_secret_ref = previous.get("secret_ref") or (
            "legacy" if previous_key_id else None
        )
        saved_secret = (
            self._get_secret(previous_key_id, previous_secret_ref)
            if previous_key_id else None
        )

        if application_key and not key_id:
            raise ValidationError("A B2 alkalmazáskulcs-azonosító megadása kötelező.")
        if key_id != previous_key_id and not application_key:
            raise ValidationError(
                "Az alkalmazáskulcs-azonosító módosításakor add meg az új alkalmazáskulcsot is.",
                code="B2_APPLICATION_KEY_REQUIRED",
            )

        if enabled:
            bucket_name = self._validate_bucket_name(bucket_name)
            if not key_id:
                raise ValidationError("A B2 alkalmazáskulcs-azonosító megadása kötelező.")
            if not application_key and not saved_secret:
                raise ValidationError("A B2 alkalmazáskulcs megadása kötelező.")

        secret_ref = previous_secret_ref
        if application_key:
            # Validate the secure backend before creating a recovery journal.
            _keyring_module()
            secret_ref = uuid4().hex
            self._write_pending_secret_rotation({
                "new_secret_ref": secret_ref,
                "old_secret_ref": previous_secret_ref,
            })

        config = {
            "enabled": enabled,
            "bucket_name": bucket_name,
            "prefix": prefix,
            "key_id": key_id,
        }
        if secret_ref:
            config["secret_ref"] = secret_ref

        try:
            if application_key:
                self._set_secret(secret_ref, application_key)
            self._write_config(config)
        except Exception:
            self._cleanup_pending_secret_rotation()
            raise

        self._cleanup_pending_secret_rotation()
        self._connection_tested = False
        return self.get_settings()

    def test_connection(self) -> dict[str, Any]:
        self._connection_tested = False
        try:
            config = self._read_config()
            client = self._client(config)
            client.test_connection(self._validate_prefix(config.get("prefix")))
        except Exception:
            self._connection_tested = False
            raise
        self._connection_tested = True
        return self.get_settings()

    def _require_enabled_config(self) -> tuple[BackblazeB2Client, dict[str, Any]]:
        config = self._read_config()
        client = self._client(config)
        return client, config

    def list_backups(self) -> list[dict[str, Any]]:
        try:
            client, config = self._require_enabled_config()
            backups = client.list_backups(self._validate_prefix(config.get("prefix")))
        except Exception:
            self._connection_tested = False
            raise
        self._connection_tested = True
        return backups

    def _make_file_name(self, tree_name: str, prefix: str) -> str:
        slug = "".join(
            char if char.isalnum() or char in "-_" else "_"
            for char in tree_name.strip().lower()
        ).strip("_")[:80] or "csaladfa"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        file_name = f"{slug}_{stamp}_{uuid4().hex[:8]}.ftree"
        return f"{prefix}/{file_name}" if prefix else file_name

    def upload_backup(self, tree_name: str, archive_path: Path) -> dict[str, Any]:
        try:
            client, config = self._require_enabled_config()
            file_name = self._make_file_name(
                tree_name, self._validate_prefix(config.get("prefix"))
            )
            uploaded = client.upload_file(file_name, archive_path)
            expected_size = archive_path.stat().st_size
            returned_name = uploaded.get("fileName")
            returned_id = uploaded.get("fileId")
            returned_size = uploaded.get("contentLength")
            returned_timestamp = uploaded.get("uploadTimestamp")
            returned_bucket_id = uploaded.get("bucketId")
            if (
                returned_name != file_name or not isinstance(returned_id, str) or not returned_id
                or not isinstance(returned_bucket_id, str) or not returned_bucket_id
                or isinstance(returned_size, bool) or not isinstance(returned_size, int) or returned_size != expected_size
                or isinstance(returned_timestamp, bool) or not isinstance(returned_timestamp, int) or returned_timestamp <= 0
            ):
                raise BackendError(
                    "A Backblaze B2 feltöltési válasza hiányos vagy nem egyezik a feltöltött fájllal.",
                    code="B2_UPLOAD_RESULT_AMBIGUOUS", status_code=502,
                )
        except Exception:
            self._connection_tested = False
            raise
        self._connection_tested = True
        return {
            "file_name": returned_name, "file_id": returned_id,
            "bucket_id": returned_bucket_id, "size": returned_size,
            "uploaded_at": returned_timestamp,
        }

    def download_backup(
        self, file_name: str, file_id: str, bucket_id: str, target_path: Path
    ) -> None:
        try:
            client, config = self._require_enabled_config()
            prefix = self._validate_prefix(config.get("prefix"))
            expected_prefix = f"{prefix}/" if prefix else ""
            if (
                not file_name.startswith(expected_prefix)
                or not file_name.lower().endswith(".ftree")
                or "\\" in file_name
                or any(part in (".", "..") for part in file_name.split("/"))
            ):
                raise ValidationError(
                    "A kiválasztott B2-mentés nem tartozik ehhez a családfa-tárhelyhez.",
                    code="B2_BACKUP_NOT_ALLOWED",
                )
            client.download_file_by_id(file_id, bucket_id, file_name, target_path)
        except Exception:
            self._connection_tested = False
            raise
        self._connection_tested = True

    def disconnect(self) -> None:
        self._cleanup_pending_secret_rotation()
        if self.pending_secret_path.exists():
            # Stop remote use, but retain both credential references and the recovery journal.
            config = self._read_config()
            config["enabled"] = False
            self._write_config(config)
            self._connection_tested = False
            raise ValidationError(
                "A B2-kapcsolat használatát leállítottuk, de a régi kulcs törlése még nem fejeződött be. A helyreállítási napló megmaradt; próbáld később újra a kapcsolat eltávolítását.",
                code="B2_KEYRING_CLEANUP_FAILED",
            )
        config = self._read_config()
        key_id = str(config.get("key_id") or "")
        secret_ref = config.get("secret_ref") or ("legacy" if key_id else None)
        if secret_ref:
            self._delete_secret(str(secret_ref))
        self.settings_path.unlink(missing_ok=True)
        self.pending_secret_path.unlink(missing_ok=True)
        self._connection_tested = False

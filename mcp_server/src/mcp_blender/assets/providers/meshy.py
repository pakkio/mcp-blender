import asyncio
import json
import os
from pathlib import Path
import httpx

from ..cache import find_cached_file
from . import _image as image_util
from .base import AssetHit, DownloadedAsset, ProviderError

# Meshy API v2 (https://docs.meshy.ai/en/api/migrate-to-v2). v1 routes
# (/openapi/v1/image-to-3d, the preview/refine "mode" flow and the per-endpoint
# GET .../{id} reads) stop working on 2027-03-15.
API_ROOT = "https://api.meshy.ai/openapi/v2"
BASE_URL = f"{API_ROOT}/text-to-3d"
IMAGE_BASE_URL = f"{API_ROOT}/image-to-3d"
TASKS_URL = f"{API_ROOT}/tasks"
# Required on every textured v2 generation request. meshy-7 stays available
# as a texture model after its 3D-generation retirement (2026-12-31).
TEXTURE_MODEL = "meshy-7"
# Follow tasks over GET /tasks/{id}/stream (server-sent events, the full task
# object roughly every 10 s) instead of polling; polling stays as fallback.
STREAM_PROGRESS = True
# Same overall budget the polling loop has (120 x 3 s).
TASK_DEADLINE_S = 360.0
_TERMINAL_FAILED = ("FAILED", "CANCELED", "EXPIRED")


def _task_id(body: dict) -> str | None:
    """v2 create returns the task object ("id"); text-to-3d also echoes the
    id as "result" for pre-v2 clients."""
    return body.get("id") or body.get("result")


def _model_url(task: dict) -> str | None:
    """v2 nests results under "output"; fall back to the v1 top-level shape."""
    output = task.get("output") or {}
    return (output.get("model_urls") or {}).get("glb") or (task.get("model_urls") or {}).get("glb") or task.get("model_url")


def _error_text(resp: httpx.Response) -> str:
    """v2 error body is {type, code, message, doc_url}; pre-auth errors are
    still just {message}."""
    try:
        body = resp.json()
    except Exception:
        return resp.text
    if isinstance(body, dict) and body.get("message"):
        code = body.get("code")
        return f"{code}: {body['message']}" if code else body["message"]
    return resp.text


class MeshyProvider:
    name = "meshy"
    requires_token = True

    def _get_token(self) -> str | None:
        return os.environ.get("MESHY_API_KEY")

    def is_available(self) -> bool:
        return bool(self._get_token())

    async def search(self, query: str, asset_type: str, limit: int) -> list[AssetHit]:
        if asset_type != "MODEL":
            return []

        token = self._get_token()
        default_gen_hit = AssetHit(
            id=f"meshy_prompt_{query.replace(' ', '_')[:30]}",
            provider=self.name,
            name=f"Meshy AI Generate: '{query}'",
            asset_type="MODEL",
            license="Proprietary / User Generated",
            requires_token=True,
            tri_count_hint=30000,
            extra={"prompt": query, "note": "Requires MESHY_API_KEY"},
        )
        if not token:
            return [default_gen_hit]

        headers = {"Authorization": f"Bearer {token}"}
        hits = [default_gen_hit]
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    TASKS_URL, headers=headers, params={"type": "text-to-3d", "page_size": max(1, min(limit, 100))}
                )
            if resp.status_code == 200:
                body = resp.json()
                task_list = body if isinstance(body, list) else body.get("data", [])
                if isinstance(task_list, list):
                    for task in task_list[:limit]:
                        tid = task.get("id")
                        if not tid:
                            continue
                        if task.get("status") != "SUCCEEDED":
                            continue
                        p = (task.get("input") or {}).get("prompt") or task.get("prompt") or f"Meshy Task {tid}"
                        if query.lower() in p.lower() or not query:
                            hits.append(
                                AssetHit(
                                    id=tid,
                                    provider=self.name,
                                    name=p,
                                    asset_type="MODEL",
                                    license="Proprietary / User Generated",
                                    requires_token=True,
                                    preview_url=(task.get("output") or {}).get("thumbnail_url") or task.get("thumbnail_url"),
                                    tri_count_hint=task.get("polycount", 30000),
                                )
                            )
        except Exception:
            pass
        return hits

    async def _poll_task(self, client: httpx.AsyncClient, headers: dict, task_id: str) -> dict:
        """Wait for a Meshy task to reach a terminal status: stream it when
        possible, otherwise poll. ProviderError (a failed task, a timeout)
        is final; any other stream problem falls back to polling."""
        if STREAM_PROGRESS:
            try:
                return await asyncio.wait_for(self._stream_task(client, headers, task_id), TASK_DEADLINE_S)
            except ProviderError:
                raise
            except asyncio.TimeoutError:
                raise ProviderError(f"Meshy generation timed out for task '{task_id}' (stream)")
            except Exception:
                pass
        return await self._poll_task_loop(client, headers, task_id)

    async def _stream_task(self, client: httpx.AsyncClient, headers: dict, task_id: str) -> dict:
        """Read GET /tasks/{id}/stream: SSE lines 'data:{task json}'. Returns
        the SUCCEEDED task; raises ProviderError on a failed one, and a plain
        error if the stream ends early (the caller then polls)."""
        url = f"{TASKS_URL}/{task_id}/stream"
        async with client.stream("GET", url, headers={**headers, "Accept": "text/event-stream"}) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"stream HTTP {resp.status_code}")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = json.loads(line[5:].strip())
                status = data.get("status")
                if status == "SUCCEEDED":
                    return data
                if status in _TERMINAL_FAILED:
                    err = (data.get("task_error") or {}).get("message") or "Unknown error"
                    raise ProviderError(f"Meshy generation {status}: {err}")
        raise RuntimeError("stream closed before the task finished")

    async def _poll_task_loop(self, client: httpx.AsyncClient, headers: dict, task_id: str) -> dict:
        """Poll a Meshy task until it reaches a terminal status. v2 serves every
        task type from the same GET /tasks/{id} route."""
        task_url = f"{TASKS_URL}/{task_id}"
        last_status = "UNKNOWN"
        for _ in range(120):
            resp = await client.get(task_url, headers=headers)
            if resp.status_code != 200:
                raise ProviderError(f"Meshy API task lookup failed: HTTP {resp.status_code} - {_error_text(resp)}")
            data = resp.json()
            last_status = data.get("status", last_status)
            if last_status == "SUCCEEDED":
                return data
            if last_status in ("FAILED", "CANCELED", "EXPIRED"):
                err = (data.get("task_error") or {}).get("message") or "Unknown error"
                raise ProviderError(f"Meshy generation {last_status}: {err}")
            await asyncio.sleep(3.0)
        raise ProviderError(f"Meshy generation timed out for task '{task_id}'. Status: {last_status}")

    async def download(
        self,
        asset_id: str,
        dest_dir: str,
        texture: bool = True,
        image_path: str | None = None,
        target_polycount: int | None = None,
    ) -> DownloadedAsset:
        """Text-to-3D uses Meshy v2's one-call flow: a single task returns
        textured geometry (texture_model). texture=False sends
        should_texture=false for a faster, untextured mesh.

        Image-to-3D ids ('<provider>_img_<sha8>') take /v2/image-to-3d instead.
        image_path must be the local file the id was derived from (the hash
        alone can't recover it).

        target_polycount turns on Meshy's remesher (should_remesh /
        target_polycount, range 100-300k) on either endpoint.
        """
        if asset_id.startswith("meshy_img_"):
            if not image_path:
                raise ProviderError(
                    f"Meshy image task '{asset_id}' needs its source image; "
                    "pass image_path again."
                )
            return await self._download_image(
                asset_id, dest_dir, image_path, target_polycount=target_polycount
            )

        cache_id = asset_id if texture else f"{asset_id}_untextured"
        if target_polycount:
            cache_id = f"{cache_id}_p{int(target_polycount)}"
        cached = find_cached_file(self.name, cache_id)
        if cached is not None:
            return DownloadedAsset(
                filepath=str(cached),
                provider=self.name,
                asset_id=asset_id,
                license="User Generated",
                attribution=f"'{asset_id}' generated by Meshy AI",
                from_cache=True,
            )

        token = self._get_token()
        if not token:
            raise ProviderError("Meshy AI requires MESHY_API_KEY environment variable.")

        headers = {"Authorization": f"Bearer {token}"}

        async with httpx.AsyncClient(timeout=60.0) as client:
            task_id = asset_id
            if asset_id.startswith("meshy_prompt_"):
                prompt = asset_id[len("meshy_prompt_"):].replace("_", " ")
                payload: dict = {"prompt": prompt}
                if texture:
                    payload["texture_model"] = TEXTURE_MODEL
                else:
                    payload["should_texture"] = False
                if target_polycount:
                    payload["should_remesh"] = True
                    payload["target_polycount"] = int(target_polycount)
                create_resp = await client.post(BASE_URL, headers=headers, json=payload)
                if create_resp.status_code not in (200, 201, 202):
                    raise ProviderError(
                        f"Meshy task creation failed: HTTP {create_resp.status_code} - {_error_text(create_resp)}"
                    )
                task_id = _task_id(create_resp.json())
                if not task_id:
                    raise ProviderError(f"No task ID returned by Meshy: {create_resp.text}")

            data = await self._poll_task(client, headers, task_id)

            model_url = _model_url(data)
            if not model_url:
                raise ProviderError(f"Meshy task '{task_id}' succeeded but returned no downloadable model URL")

            glb_resp = await client.get(model_url)
            if glb_resp.status_code != 200:
                raise ProviderError(f"Failed to download GLB from Meshy: HTTP {glb_resp.status_code}")

        out_file = Path(dest_dir) / f"{cache_id}.glb"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(glb_resp.content)

        return DownloadedAsset(
            filepath=str(out_file),
            provider=self.name,
            asset_id=asset_id,
            license="User Generated",
            attribution=f"'{asset_id}' generated by Meshy AI" + ("" if texture else " (untextured preview)"),
            from_cache=False,
        )

    async def _download_image(
        self, asset_id: str, dest_dir: str, image_path: str, target_polycount: int | None = None
    ) -> DownloadedAsset:
        """Single-stage image-to-3D: upload the local image as a base64 data
        URI, poll, download the GLB. Textured via texture_model, like the
        one-call text-to-3d flow.

        target_polycount turns on Meshy's own remesher. Left off, a single
        generation comes back at roughly two million triangles, which then has
        to be downloaded, imported and locally reduced; asking for the budget
        up front makes all three cheap. The budget is part of the cache key,
        since the same picture at a different budget is a different model."""
        if target_polycount:
            asset_id = f"{asset_id}_p{int(target_polycount)}"
        cached = find_cached_file(self.name, asset_id)
        if cached is not None:
            return DownloadedAsset(
                filepath=str(cached),
                provider=self.name,
                asset_id=asset_id,
                license="User Generated",
                attribution=f"'{asset_id}' generated by Meshy AI (image-to-3d)",
                from_cache=True,
            )

        token = self._get_token()
        if not token:
            raise ProviderError("Meshy AI requires MESHY_API_KEY environment variable.")

        headers = {"Authorization": f"Bearer {token}"}
        payload = {"image_url": image_util.to_data_uri(image_path), "texture_model": TEXTURE_MODEL}
        if target_polycount:
            payload["should_remesh"] = True
            payload["target_polycount"] = int(target_polycount)

        async with httpx.AsyncClient(timeout=60.0) as client:
            create_resp = await client.post(IMAGE_BASE_URL, headers=headers, json=payload)
            if create_resp.status_code not in (200, 201, 202):
                raise ProviderError(
                    f"Meshy image-to-3d task creation failed: HTTP {create_resp.status_code} - {_error_text(create_resp)}"
                )
            task_id = _task_id(create_resp.json())
            if not task_id:
                raise ProviderError(f"No task ID returned by Meshy: {create_resp.text}")

            data = await self._poll_task(client, headers, task_id)

            model_url = _model_url(data)
            if not model_url:
                raise ProviderError(f"Meshy task '{task_id}' succeeded but returned no downloadable model URL")

            glb_resp = await client.get(model_url)
            if glb_resp.status_code != 200:
                raise ProviderError(f"Failed to download GLB from Meshy: HTTP {glb_resp.status_code}")

        out_file = Path(dest_dir) / f"{asset_id}.glb"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(glb_resp.content)

        return DownloadedAsset(
            filepath=str(out_file),
            provider=self.name,
            asset_id=asset_id,
            license="User Generated",
            attribution=f"'{asset_id}' generated by Meshy AI (image-to-3d)",
            from_cache=False,
        )

"""Limits, worker slots, temp files. processed() yields posts ready for upload.

Blur / cover / watermark work on PHOTOS only. Videos and GIFs are never downloaded or touched:
they are sent on by file_id, so they are fast and keep their original quality.
"""
import asyncio
import contextlib
import logging
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from media import image
from media.detect import BASE_DEPS, Detectors, ensure_media_deps
from media.errors import MediaError
from media.settings import active, blur_on

log = logging.getLogger("media")
PREFIX = "fwdmedia_"
MAX_WAITING = 30


def media_type(post):
    """'image', 'video' or None (passes through untouched)."""
    if post.kind == "photo":
        return "image"
    if post.kind in ("video", "animation"):
        return "video"
    if post.kind == "document":
        if post.mime == "image/gif" or post.mime.startswith("video/"):
            return "video"
        if post.mime.startswith("image/"):
            return "image"
    return None


class MediaStage:
    def __init__(self, bot, cfg):
        self.bot, self.cfg = bot, cfg
        self.detectors = Detectors()
        self.slots = asyncio.Semaphore(cfg.media_workers)
        self.waiting = 0
        self._deps_ok = False
        for old in Path(tempfile.gettempdir()).glob(PREFIX + "*"):  # left by a crash
            shutil.rmtree(old, ignore_errors=True)

    @contextlib.asynccontextmanager
    async def processed(self, messages: dict, posts: list, fx: dict, logo: bytes = None,
                        client=None, local: bool = False):
        """messages: {id: Message}. Files live only inside the `async with` block.

        client: who downloads (default: the bot). local=True downloads every non-video file post, because a
        file_id of another account cannot be sent by the bot. Videos / GIFs are never downloaded.
        """
        fx_on = active(fx)

        def mode(p):
            kind = media_type(p)
            if kind == "video":
                return None
            if kind == "image" and fx_on:
                return "fx"
            return "plain" if local and p.file_id else None

        if not any(mode(p) for p in posts):
            yield posts
            return
        with tempfile.TemporaryDirectory(prefix=PREFIX) as tmp:
            ready = []
            for p in posts:
                m = mode(p)
                ready.append(await self._queued(client or self.bot, messages[p.id], p, fx, logo,
                                                Path(tmp) / str(p.id), m == "fx") if m else p)
            yield ready

    async def _queued(self, client, msg, post, fx, logo, folder, apply_fx):
        if apply_fx and post.size > self.cfg.media_max_mb * 1024 * 1024:
            raise MediaError(f"File is larger than {self.cfg.media_max_mb} MB")
        if self.waiting >= MAX_WAITING:
            raise MediaError("Media queue is full")
        self.waiting += 1
        try:
            async with self.slots:
                work = self._one(client, msg, post, fx, logo, folder) if apply_fx \
                    else self._plain(client, msg, post, folder)
                return await asyncio.wait_for(work, self.cfg.media_timeout)
        except asyncio.TimeoutError:
            raise MediaError("Processing timed out") from None
        except MediaError:
            raise
        except Exception as e:
            log.exception("media processing failed")
            raise MediaError(f"Processing failed: {type(e).__name__}") from e
        finally:
            self.waiting -= 1

    async def _plain(self, client, msg, post, folder):
        """Download only, no effects (used to move a post between accounts)."""
        folder.mkdir(parents=True)
        name = re.sub(r"[^\w\-. ]", "_", post.file_name or "").lstrip(".")[:80] or ("photo.jpg" if post.kind == "photo" else "file")
        src = await client.download_media(msg, file_name=str(folder / name))
        if not src:
            raise MediaError("Download failed")
        return replace(post, path=src)

    async def _one(self, client, msg, post, fx, logo, folder):
        """Photo: blur -> cover -> watermark."""
        folder.mkdir(parents=True)
        blur = blur_on(fx)
        if not self._deps_ok:  # numpy / opencv / pillow are installed on first use, not at every start
            missing = await asyncio.to_thread(ensure_media_deps, BASE_DEPS)
            if missing:
                raise MediaError("Missing packages: pip install " + " ".join(missing))
            self._deps_ok = True
        if blur:
            await asyncio.to_thread(self.detectors.load, fx)
        src = await client.download_media(msg, file_name=str(folder / "source"))
        if not src:
            raise MediaError("Download failed")
        stem = re.sub(r"[^\w\- .]", "_", Path(post.file_name or "media").stem)[:60] or "media"
        out = folder / f"{stem}{'.png' if post.mime == 'image/png' else '.jpg'}"

        def work():
            img = image.load_bgr(src)
            if blur:
                image.blur_boxes(img, self.detectors.boxes(img, fx))
            img = image.cover(img, fx)
            image.stamp(img, image.watermark_layer(img.shape[1], img.shape[0], fx, logo))
            image.save(img, str(out))

        await asyncio.to_thread(work)
        return replace(post, path=str(out))

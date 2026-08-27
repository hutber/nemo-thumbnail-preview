"""Unit tests for rendering/cache behavior and Nemo view-policy resolution."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from nemo_folder_thumbnails.core import (
    Config,
    _make_montage,
    cache_paths,
    discover_media,
    ensure_folder_thumbnail,
    owns_icon,
)
from nemo_folder_thumbnails.view_policy import resolve_view_state


class ThumbnailTests(unittest.TestCase):
    """Exercise the renderer entirely within an isolated temporary directory."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.folder = self.root / "album"
        self.folder.mkdir()
        self.config = Config(cache_dir=self.root / "cache", icon_size=256)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def image(self, name: str, color: tuple[int, int, int]) -> Path:
        """Create a small deterministic source image for a test case."""

        path = self.folder / name
        Image.new("RGB", (320, 180), color).save(path)
        return path

    def test_no_images_produces_no_icon(self) -> None:
        outcome = ensure_folder_thumbnail(self.folder, self.config)
        self.assertIsNone(outcome.icon_path)
        self.assertEqual("no-images", outcome.reason)

    def test_renders_and_reuses_cached_icon(self) -> None:
        self.image("IMG_20200101_120000.jpg", (255, 0, 0))
        self.image("IMG_20210101_120000.jpg", (0, 255, 0))
        outcome = ensure_folder_thumbnail(self.folder, self.config)
        self.assertTrue(outcome.rendered)
        self.assertIsNotNone(outcome.icon_path)
        with Image.open(outcome.icon_path) as icon:
            self.assertEqual((256, 256), icon.size)
            self.assertEqual("RGBA", icon.mode)

        cached = ensure_folder_thumbnail(self.folder, self.config)
        self.assertFalse(cached.rendered)
        self.assertEqual("cache-hit", cached.reason)

    def test_named_cover_is_used_alone(self) -> None:
        cover = self.image("cover.jpg", (12, 34, 56))
        self.image("IMG_20240101_120000.jpg", (200, 100, 50))
        candidates, _ = discover_media(self.folder, self.config)
        self.assertEqual(cover, candidates[0].path)
        self.assertTrue(candidates[0].named_cover)

        outcome = ensure_folder_thumbnail(self.folder, self.config)
        self.assertEqual(1, outcome.source_count)
        _, state_path = cache_paths(self.folder, self.config)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual([str(cover)], state["rendered_sources"])

    def test_searches_one_subfolder_level_only(self) -> None:
        album = self.folder / "nested-album"
        too_deep = album / "too-deep"
        too_deep.mkdir(parents=True)
        nested_image = album / "nested.jpg"
        Image.new("RGB", (100, 100), (10, 20, 30)).save(nested_image)
        Image.new("RGB", (100, 100), (30, 20, 10)).save(too_deep / "ignored.jpg")

        candidates, _ = discover_media(self.folder, self.config)
        paths = {candidate.path for candidate in candidates}
        self.assertIn(nested_image, paths)
        self.assertNotIn(too_deep / "ignored.jpg", paths)

    def test_video_uses_matching_camera_thumbnail(self) -> None:
        video = self.folder / "GX010001.MP4"
        camera_thumbnail = self.folder / "GX010001.THM"
        video.write_bytes(b"not decoded because a sidecar exists")
        Image.new("RGB", (160, 120), (40, 80, 120)).save(
            camera_thumbnail, format="JPEG"
        )

        candidates, _ = discover_media(self.folder, self.config)
        self.assertEqual(1, len(candidates))
        self.assertEqual("video", candidates[0].media_type)
        self.assertEqual(camera_thumbnail, candidates[0].preview_path)

        outcome = ensure_folder_thumbnail(self.folder, self.config)
        self.assertTrue(outcome.rendered)
        self.assertEqual(1, outcome.source_count)
        _, state_path = cache_paths(self.folder, self.config)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual([str(video)], state["rendered_sources"])

    def test_video_tile_has_play_badge(self) -> None:
        source = Image.new("RGBA", (200, 100), (40, 80, 120, 255))
        photo_montage = _make_montage([(source, "image")], 200, 100)
        video_montage = _make_montage([(source, "video")], 200, 100)

        # The badge occupies the lower-right corner; a photo keeps the source
        # pixel while a video receives the dark translucent play-button layer.
        self.assertEqual((40, 80, 120, 255), photo_montage.getpixel((180, 80)))
        self.assertNotEqual(photo_montage.getpixel((180, 80)), video_montage.getpixel((180, 80)))

    @unittest.skipUnless(shutil.which("pdftocairo"), "pdftocairo is required")
    def test_pdf_first_page_is_used(self) -> None:
        document = self.folder / "guide.pdf"
        Image.new("RGB", (300, 500), (245, 240, 220)).save(document, "PDF")

        candidates, _ = discover_media(self.folder, self.config)
        self.assertEqual(1, len(candidates))
        self.assertEqual("pdf", candidates[0].media_type)

        outcome = ensure_folder_thumbnail(self.folder, self.config)
        self.assertTrue(outcome.rendered)
        self.assertEqual(1, outcome.source_count)
        _, state_path = cache_paths(self.folder, self.config)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual([str(document)], state["rendered_sources"])

    def test_pdf_tile_has_pdf_badge(self) -> None:
        source = Image.new("RGBA", (200, 100), (245, 240, 220, 255))
        photo_montage = _make_montage([(source, "image")], 200, 100)
        pdf_montage = _make_montage([(source, "pdf")], 200, 100)

        self.assertEqual((245, 240, 220, 255), photo_montage.getpixel((180, 80)))
        self.assertNotEqual(photo_montage.getpixel((180, 80)), pdf_montage.getpixel((180, 80)))

    def test_icon_ownership_is_limited_to_cache(self) -> None:
        icon_path, _ = cache_paths(self.folder, self.config)
        self.assertTrue(owns_icon(icon_path.absolute().as_uri(), self.config.cache_dir))
        self.assertFalse(owns_icon("file:///tmp/folder-manual.png", self.config.cache_dir))
        self.assertFalse(owns_icon(None, self.config.cache_dir))


class ViewPolicyTests(unittest.TestCase):
    """Verify view decisions without requiring GSettings or a running Nemo."""

    def test_large_inherited_icon_view_is_active(self) -> None:
        state = resolve_view_state(
            [{}, {"icon_zoom": "6"}, {"view": "OAFIID:Nemo_File_Manager_Icon_View"}],
            default_view="list-view",
            default_zoom=3,
            ignore_view_metadata=False,
            inherit_folder_view=True,
            minimum_zoom_level=4,
        )
        self.assertTrue(state.active)
        self.assertEqual(6, state.zoom_level)

    def test_list_and_small_icon_views_are_inactive(self) -> None:
        list_state = resolve_view_state(
            [{"view": "list-view", "icon_zoom": "6"}],
            default_view="icon-view",
            default_zoom=6,
            ignore_view_metadata=False,
            inherit_folder_view=True,
            minimum_zoom_level=4,
        )
        small_state = resolve_view_state(
            [{"view": "OAFIID:Nemo_File_Manager_Icon_View", "icon_zoom": "3"}],
            default_view="icon-view",
            default_zoom=6,
            ignore_view_metadata=False,
            inherit_folder_view=True,
            minimum_zoom_level=4,
        )
        self.assertFalse(list_state.active)
        self.assertFalse(small_state.active)


if __name__ == "__main__":
    unittest.main()

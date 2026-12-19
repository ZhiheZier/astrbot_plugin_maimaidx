import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from .. import DX_CN_VERSION, DX_VERSION, VERSION_MAP
from ..command import mai_table
from ..libraries import maimaidx_merge as merge, maimaidx_music_info as info
from ..libraries import maimaidx_player_score as scores
from ..libraries.maimaidx_music import SongList, mai
from ..libraries.maimaidx_resources import SOURCE_PACKS
from .test_help_image import command_decorators
from .test_upstream_158 import chart, song


class CircleVersionTest(unittest.IsolatedAsyncioTestCase):
    def test_plate_commands_share_catalogue_but_keep_individual_titles(self):
        routes = command_decorators()
        self.assertEqual(DX_CN_VERSION['舞萌DX 2027'], ('丸&廻', DX_VERSION['丸']))
        for key in ('丸', '廻'):
            self.assertEqual(VERSION_MAP[key], ([DX_VERSION['丸']], '丸&廻'))
            for plan in ('極', '极', '将', '神', '舞舞'):
                title = key + plan
                self.assertRegex('/' + title + '完成表', routes['table_pfm'][1])
                self.assertEqual(mai_table.parse_plate_table_args(title), (key, plan, 1))
                for suffix in ('进度', '进度表'):
                    request = '/' + title + suffix + ' Alice'
                    self.assertIsNotNone(re.fullmatch(routes['plate_process'][1], request))
                    self.assertEqual(mai_table.parse_plate_progress_request(request), (key, plan, 'Alice'))

    async def test_lxns_subversions_keep_the_current_cn_version(self):
        catalog = merge.LXSongs(
            versions=[{'title': '舞萌DX 2026', 'version': 2600}, {'title': '舞萌DX 2027', 'version': 2700}],
            songs=[{'id': index, 'title': str(index), 'difficulties': {
                'dx': [{'version': version, 'notes': {'tap': 5}}]}}
                for index, version in enumerate((2601, 2700, 2703), 1)],
        )
        with patch.object(merge, 'writefile', AsyncMock()):
            songs, _ = await merge.merge_music_data(diving_fish_list=[], lxns_list=catalog, stats_map={})
        self.assertEqual([(s.version_str, s.isnew) for s in songs], [
            (DX_VERSION['彩'], False), (DX_VERSION['丸'], True), (DX_VERSION['丸'], True),
        ])

    def test_rise_new_pool_includes_prism_plus_and_both_circle_versions(self):
        for key, expected_pool in (('鏡', 'SD'), ('彩', 'DX'), ('丸', 'DX'), ('廻', 'DX')):
            with self.subTest(version=key):
                track = song()
                track.version_str = DX_VERSION[key]
                with patch.object(mai, 'total_list', SongList([track])):
                    for pool in ('SD', 'DX'):
                        rows, _ = scores.get_rise_score_list({}, pool, [])
                        self.assertEqual(bool(rows), pool == expected_pool)

    async def test_rise_report_uses_b15_cutoff_for_prism_plus(self):
        track = song(10122, ds=13.5)
        track.version_str = DX_VERSION['彩']
        sd = [chart(20000 + n, 250) for n in range(35)]
        dx = [chart(21000 + n, 300) for n in range(15)]
        user = SimpleNamespace(charts=SimpleNamespace(sd=sd, dx=dx))
        draw = AsyncMock(return_value=Image.new('RGBA', (1, 1)))
        with (
            patch.object(mai, 'total_list', SongList([track])),
            patch.object(scores, 'get_player_b50_userinfo', AsyncMock(return_value=user)),
            patch.object(scores, 'get_plate', AsyncMock(return_value=[])),
            patch.object(scores, 'tricolor_gradient', return_value=Image.new('RGBA', (1, 1))),
            patch.object(scores, 'DrawScore', return_value=SimpleNamespace(draw_rise=draw)),
            patch.object(scores, 'image_to_base64', return_value='test-image'),
        ):
            await scores.rise_score_data(None, username='Alice', level='14', score=3)

        draw.assert_awaited_once()
        old_rows, old_cutoff, new_rows, new_cutoff = draw.await_args.args
        self.assertEqual((old_cutoff, new_cutoff), (250, 300))
        self.assertFalse(old_rows)
        self.assertEqual({row.song_id for row in new_rows}, {10122})
        self.assertTrue(all(row.ra - new_cutoff == 3 for row in new_rows))

    def test_rank_names_match_case_sensitive_assets(self):
        for rate, filename in [('d', 'D'), ('sss', 'SSS'), ('ssp', 'SSp'), ('sssp', 'SSSP')]:
            expected = Path(f'UI_TTR_Rank_{filename}.png')
            with (patch.object(scores, 'themed_path', side_effect=lambda _, name: Path(name)),
                  patch.object(Path, 'is_file', autospec=True, side_effect=lambda path: path.name == expected.name)):
                self.assertEqual(scores._rise_rank_path(scores.Theme.CIRCLE, rate).name, expected.name)

    def test_missing_circle_logo_falls_back_to_text(self):
        image = Image.new('RGBA', (190, 100))
        with tempfile.TemporaryDirectory() as directory, patch.object(info, 'maimaidir', Path(directory)):
            with patch.object(info.DrawText, 'draw') as draw:
                info._draw_version_logo(image, DX_VERSION['廻'], (0, 0))
                self.assertEqual(draw.call_args.args[3], 'CiRCLE PLUS')
            Image.new('RGBA', (2, 2), 'red').save(Path(directory) / f'{DX_VERSION["丸"]}.png')
            info._draw_version_logo(image, DX_VERSION['丸'], (0, 0))
            self.assertEqual(image.getpixel((90, 45)), (255, 0, 0, 255))

    def test_new_resource_pack_does_not_replace_the_previous_increment(self):
        packs = {pack['version']: pack for pack in SOURCE_PACKS}
        self.assertIn('3.1.5', packs)
        self.assertIn('Resource%203.1.8%20UPDATE.7z', packs['3.1.8']['url'])

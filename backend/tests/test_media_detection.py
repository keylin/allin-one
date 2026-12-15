"""媒体检测单元测试

回归背景（2026-12-15）：RSSHub followings/dynamic 路由的条目 link 永远是
t.bilibili.com 动态页，真实视频地址只在 embed=1 时以 player.bilibili.com
iframe 形式出现在描述 HTML 里。前端曾把任何含 bilibili.com 的 URL 都当
可嵌入视频，渲染出「不支持的视频平台」黑框。修复后采集端应从 iframe
提取并归一化视频地址，登记为 referenced asset。
"""

from app.services.media_detection import (
    detect_media_for_content,
    detect_media_from_embed_html,
    feed_may_contain_embed_player,
    normalize_bili_player_url,
)

IFRAME_BVID = (
    '<iframe width="640" height="360" '
    'src="https://player.bilibili.com/player.html?aid=113506436591234&amp;bvid=BV1ABC411c7mD" '
    'frameborder="0" allowfullscreen></iframe>'
)
IFRAME_AID_ONLY = (
    '<iframe src="https://player.bilibili.com/player.html?aid=170001" '
    'frameborder="0" allowfullscreen></iframe>'
)


class TestNormalizeBiliPlayerUrl:
    def test_bvid_preferred_over_aid(self):
        src = 'https://player.bilibili.com/player.html?aid=113506436591234&bvid=BV1ABC411c7mD'
        assert normalize_bili_player_url(src) == 'https://www.bilibili.com/video/BV1ABC411c7mD'

    def test_html_entity_unescaped(self):
        src = 'https://player.bilibili.com/player.html?aid=123&amp;bvid=BV1xx411c7mD'
        assert normalize_bili_player_url(src) == 'https://www.bilibili.com/video/BV1xx411c7mD'

    def test_aid_fallback(self):
        src = 'https://player.bilibili.com/player.html?aid=170001'
        assert normalize_bili_player_url(src) == 'https://www.bilibili.com/video/av170001'

    def test_protocol_relative_src(self):
        src = '//player.bilibili.com/player.html?bvid=BV1xx411c7mD'
        assert normalize_bili_player_url(src) == 'https://www.bilibili.com/video/BV1xx411c7mD'

    def test_no_ids_returns_none(self):
        assert normalize_bili_player_url('https://player.bilibili.com/player.html?page=1') is None

    def test_malformed_bvid_falls_back_to_aid(self):
        src = 'https://player.bilibili.com/player.html?aid=170001&bvid=not-a-bvid'
        assert normalize_bili_player_url(src) == 'https://www.bilibili.com/video/av170001'


class TestDetectMediaFromEmbedHtml:
    def test_summary_iframe(self):
        raw = {'summary': f'视频简介<br />{IFRAME_BVID}'}
        dets = detect_media_from_embed_html(raw)
        assert len(dets) == 1
        assert dets[0].media_type == 'video'
        assert dets[0].original_url == 'https://www.bilibili.com/video/BV1ABC411c7mD'
        assert dets[0].detection_source == 'embed_iframe'

    def test_content_value_iframe(self):
        raw = {'content': [{'value': IFRAME_AID_ONLY, 'type': 'text/html'}]}
        dets = detect_media_from_embed_html(raw)
        assert len(dets) == 1
        assert dets[0].original_url == 'https://www.bilibili.com/video/av170001'

    def test_dedup_across_fields(self):
        raw = {'summary': IFRAME_BVID, 'content': [{'value': IFRAME_BVID}]}
        assert len(detect_media_from_embed_html(raw)) == 1

    def test_no_iframe_no_detection(self):
        raw = {'summary': '纯文字动态 <img src="http://i2.hdslb.com/bfs/new_dyn/x.png" />'}
        assert detect_media_from_embed_html(raw) == []

    def test_non_player_iframe_ignored(self):
        raw = {'summary': '<iframe src="https://example.com/embed/x"></iframe>'}
        assert detect_media_from_embed_html(raw) == []

    def test_non_string_fields_safe(self):
        assert detect_media_from_embed_html({'summary': None, 'content': [42, {}]}) == []


class TestDetectMediaForContent:
    def test_dynamic_url_with_embed_iframe(self):
        """t.bilibili.com 动态页 + 描述 iframe → 提取出视频页 URL"""
        url = 'https://t.bilibili.com/1281995300642226199'
        raw = {'summary': f'想进AI行业<br />{IFRAME_BVID}'}
        dets = detect_media_for_content(url, raw)
        assert len(dets) == 1
        assert dets[0].original_url == 'https://www.bilibili.com/video/BV1ABC411c7mD'

    def test_dynamic_url_without_iframe_no_media(self):
        """图文/纯文字动态（embed 里没有播放器）不应登记视频 asset"""
        url = 'https://t.bilibili.com/1281926014238195749'
        raw = {'summary': '分享图片<br /><img src="http://i0.hdslb.com/bfs/new_dyn/x.png" />'}
        assert detect_media_for_content(url, raw) == []

    def test_video_url_and_iframe_dedup(self):
        """user/video 路由：URL 模式与 iframe 提取同一视频，只登记一次"""
        url = 'https://www.bilibili.com/video/BV1ABC411c7mD'
        raw = {'summary': IFRAME_BVID}
        dets = detect_media_for_content(url, raw)
        assert len(dets) == 1
        assert dets[0].detection_source == 'url_pattern'

    def test_enclosure_still_detected(self):
        raw = {'enclosures': [{'href': 'https://cdn.example.com/a.mp4', 'type': 'video/mp4'}]}
        dets = detect_media_for_content(None, raw)
        assert len(dets) == 1
        assert dets[0].detection_source == 'enclosure'


class TestFeedMayContainEmbedPlayer:
    def test_marker_present(self):
        assert feed_may_contain_embed_player(f'<description>{IFRAME_BVID}</description>')

    def test_marker_absent(self):
        assert not feed_may_contain_embed_player('<description>普通文字</description>')
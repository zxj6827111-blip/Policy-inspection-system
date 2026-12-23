from datetime import date

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.collector import (
    BrowserCollector,
    DETAIL_BODY_TEXT_SELECTOR,
    DETAIL_LINK_AREA_SELECTORS,
    attachment_payload_error,
    comparable_title,
    extract_labeled_value,
    is_attachment_url,
    is_district_list_response,
    parse_iso_date,
    policy_list_item_from_api,
)
from app.config import SCAN_TARGETS, SafetyConfig
from app.domain import RelatedLink, SafetyPause
from app.safety import SafetyController
from app.putuo_body import clean_putuo_body_text
from app.putuo_collector import PutuoDistrictCollector, parse_putuo_date, putuo_list_item_from_api


def test_parse_list_metadata_values():
    text = "发文单位：上海市普陀区人民政府\n发布日期：2026-07-03\n文号：普府〔2026〕54号"
    assert extract_labeled_value(text, "发文单位") == "上海市普陀区人民政府"
    assert parse_iso_date(extract_labeled_value(text, "发布日期")) == date(2026, 7, 3)
    assert extract_labeled_value(text, "文号") == "普府〔2026〕54号"


def test_public_list_record_provides_stable_detail_url_and_date():
    item = policy_list_item_from_api(
        {
            "title": "测试文件",
            "businessId": "0075204477",
            "siteId": "0075",
            "publishDate": "2026-07-03 09:49:12",
        },
        "普陀区",
        1,
        0,
    )
    assert item.url == "https://www.shanghai.gov.cn/zhengce/detail?businessId=0075204477&siteId=0075"
    assert item.published_date == date(2026, 7, 3)


def test_comparable_title_ignores_rendering_whitespace_and_full_width_forms():
    assert comparable_title("上海　政策\n文件") == comparable_title("上海 政策文件")


def test_comparable_title_unescapes_html_entities():
    assert comparable_title("《&#60;淮安市古淮河保护条例&#62;》") == comparable_title("《<淮安市古淮河保护条例>》")


@pytest.mark.asyncio
async def test_detail_metadata_reloads_once_after_transient_timeout(monkeypatch):
    class DelayedDetailPage:
        url = "https://example.test/detail"

        def __init__(self):
            self.wait_calls = 0

        async def wait_for_function(self, _script, timeout):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise PlaywrightTimeout("first render was incomplete")

    collector = BrowserCollector(None, None)
    reloaded = []

    async def safe_goto(page, url):
        reloaded.append((page, url))

    monkeypatch.setattr(collector, "safe_goto", safe_goto)
    page = DelayedDetailPage()
    await collector._wait_for_detail_metadata(page)

    assert page.wait_calls == 2
    assert reloaded == [(page, page.url)]


class FakeRobotsResponse:
    def __init__(self, status, content_type):
        self.status = status
        self.content_type = content_type

    async def header_value(self, name):
        assert name == "content-type"
        return self.content_type


class FakeRobotsPage:
    def __init__(self, text):
        self.text = text

    def locator(self, name):
        assert name == "body"
        return self

    async def inner_text(self):
        return self.text


@pytest.mark.asyncio
async def test_missing_main_site_robots_does_not_block_scan(monkeypatch):
    collector = BrowserCollector(None, None)
    collector.page = FakeRobotsPage("not found")

    async def safe_goto(_page, _url):
        return FakeRobotsResponse(404, "text/html")

    monkeypatch.setattr(collector, "safe_goto", safe_goto)
    await collector.check_robots()

    assert collector._robots is None


@pytest.mark.asyncio
async def test_main_site_robots_are_enforced_only_for_plain_text_response(monkeypatch):
    collector = BrowserCollector(None, None)
    collector.page = FakeRobotsPage("User-agent: *\nDisallow: /private")
    allowed = []

    async def safe_goto(_page, _url):
        return FakeRobotsResponse(200, "text/plain; charset=utf-8")

    monkeypatch.setattr(collector, "safe_goto", safe_goto)
    monkeypatch.setattr(collector, "ensure_allowed", allowed.append)
    await collector.check_robots()

    assert collector._robots is not None
    assert collector._robots.can_fetch("*", "https://www.shanghai.gov.cn/private") is False
    assert allowed == ["https://www.shanghai.gov.cn/zhengce/more?level=district&siteId=all"]


def test_public_list_record_missing_identity_pauses():
    with pytest.raises(SafetyPause, match="缺少 businessId"):
        policy_list_item_from_api({"title": "测试文件"}, "普陀区", 1, 0)


def test_public_list_record_ignores_hidden_api_related_links():
    item = policy_list_item_from_api(
        {
            "title": "测试文件",
            "businessId": "0075204036",
            "siteId": "0075",
            "relates": [{"id": "abc123", "title": "政策解读"}],
            "affairs": [{"link": "https://example.test/service"}],
        },
        "普陀区",
        1,
        0,
    )
    assert item.related_links == []


def test_attachment_extension_in_download_query_is_detected():
    assert is_attachment_url(
        "https://www.shanghai.gov.cn/gwk/resource/file?pathname=2/0075/a/report.pdf&filename=report.pdf"
    )


def test_district_response_match_requires_exact_single_site():
    class Request:
        post_data = '{"siteIdList":["0075"]}'

    class Response:
        url = "https://www.shanghai.gov.cn/gwk/policy/page"
        request = Request()

    assert is_district_list_response(Response(), "0075")
    Response.request.post_data = '{"siteIdList":["0070","0075"]}'
    assert not is_district_list_response(Response(), "0075")


def test_putuo_public_api_record_keeps_source_and_relative_detail_url():
    item = putuo_list_item_from_api(
        {"title": "普陀区政府文件", "url": "/zhengwu/zdgkml-qzfwj/2026/188/204477.html", "display_date": "2026-07-03"},
        1,
        0,
    )
    assert item.district == "普陀区"
    assert item.source_site == "区级网站·普陀区"
    assert item.url == "https://www.shpt.gov.cn/zhengwu/zdgkml-qzfwj/2026/188/204477.html"
    assert item.published_date == date(2026, 7, 3)


def test_putuo_date_parser_accepts_metadata_format():
    assert parse_putuo_date("2026年07月03日") == date(2026, 7, 3)


class PutuoDetailPage:
    url = "https://www.shpt.gov.cn/zhengwu/zdgkml-qzfwj/2026/188/204477.html"

    def __init__(self, text, metadata_items=None, article_text=None):
        self.text = text
        self.metadata_items = metadata_items or []
        self.article_text = article_text

    def locator(self, selector):
        if selector == "body":
            return FakeLocator(self.text)
        if selector == "#ivs_content, .Article_content":
            return FakeLocator(self.article_text or "", count=1 if self.article_text is not None else 0)
        if selector == "article, .article-content, .TRS_Editor":
            return FakeLocator("", count=0)
        if selector == "h1":
            return FakeLocator("测试政策标题")
        if selector == "a":
            return FakeLocator(items=[])
        if selector == ".article-info .col-md-7, .article-info .col-md-5":
            return FakeLocator(items=self.metadata_items)
        return FakeLocator("", count=0)


@pytest.mark.asyncio
async def test_putuo_detail_extracts_all_seven_header_fields():
    detail = await PutuoDistrictCollector(None, None, SCAN_TARGETS["putuo_government"])._parse_putuo_detail(
        PutuoDetailPage(
            """索引号：SY310107202603028
主题分类：土地
公开属性：主动公开
成文日期：2026年07月03日
发文字号：普府〔2026〕54号
发布日期：2026年07月03日
公开主体：上海市普陀区人民政府
正文内容"""
        ),
        "后备标题",
    )
    assert detail.header_detected is True
    assert detail.missing_fields == []
    assert detail.invalid_fields == []
    assert detail.record is not None
    assert detail.record.source_id == "SY310107202603028"
    assert detail.record.topic_category == "土地"
    assert detail.record.disclosure_attribute == "主动公开"
    assert detail.record.authored_date == detail.record.published_date == date(2026, 7, 3)
    assert detail.record.page_document_number == "普府〔2026〕54号"
    assert detail.record.issuing_agency == "上海市普陀区人民政府"


@pytest.mark.asyncio
async def test_putuo_detail_extracts_metadata_from_adjacent_spans():
    metadata_items = [
        {"label": "索引号：", "value": "SY310107202601607"},
        {"label": "主题分类：", "value": "其他"},
        {"label": "公开属性：", "value": "主动公开"},
        {"label": "成文日期：", "value": "2026年04月09日"},
        {"label": "发文字号：", "value": "普委〔2026〕37号"},
        {"label": "发布日期：", "value": "2026年04月30日"},
        {"label": "公开主体：", "value": "中共上海市普陀区委员会 上海市普陀区人民政府"},
    ]
    detail = await PutuoDistrictCollector(None, None, SCAN_TARGETS["putuo_party_government"])._parse_putuo_detail(
        PutuoDetailPage(
            """索引号：
SY310107202601607
主题分类：
其他
公开属性：
主动公开
成文日期：
2026年04月09日
发文字号：
普委〔2026〕37号
发布日期：
2026年04月30日
公开主体：
中共上海市普陀区委员会 上海市普陀区人民政府""",
            metadata_items,
        ),
        "后备标题",
    )

    assert detail.missing_fields == []
    assert detail.invalid_fields == []
    assert detail.record is not None
    assert detail.record.source_id == "SY310107202601607"
    assert detail.record.authored_date == date(2026, 4, 9)
    assert detail.record.published_date == date(2026, 4, 30)
    assert detail.record.page_document_number == "普委〔2026〕37号"
    assert detail.record.issuing_agency == "中共上海市普陀区委员会 上海市普陀区人民政府"


@pytest.mark.asyncio
async def test_putuo_detail_prefers_real_article_container_over_page_chrome():
    page_text = "无障碍操作说明 跳转到网站导航区\n索引号：SY1\n公开主体：普陀区人民政府\n页脚"
    detail = await PutuoDistrictCollector(None, None, SCAN_TARGETS["putuo_government"])._parse_putuo_detail(
        PutuoDetailPage(page_text, article_text="真正的政策正文\n第二段"),
        "测试标题",
    )

    assert detail.record is not None
    assert detail.record.body_text == "真正的政策正文\n第二段"
    assert "跳转到网站导航区" not in detail.record.body_text


def test_clean_putuo_body_text_only_changes_strongly_identified_page_chrome():
    title = "测试政策"
    polluted = f"""无障碍操作说明 跳转到网站导航区
{title}
索引号：
SY1
主题分类：
其他
公开属性：
主动公开
成文日期：
2026年1月1日
发文字号：
普府〔2026〕1号
发布日期：
2026年1月2日
公开主体：
上海市普陀区人民政府

正文内容

分享：
关闭窗口"""
    clean = "正常正文\n分享工作经验，不是页面页脚。"

    assert clean_putuo_body_text(polluted, title) == "正文内容"
    assert clean_putuo_body_text(clean, title) == clean


class FakePutuoApiResponse:
    status = 200

    def __init__(self, payload):
        self.payload = payload
        self.disposed = False

    async def text(self):
        return "ok"

    async def json(self):
        return self.payload

    async def dispose(self):
        self.disposed = True


class FakePutuoApiRequest:
    def __init__(self, payload):
        self.payload = payload
        self.data = None

    async def post(self, _url, *, data, timeout, fail_on_status_code):
        self.data = data
        assert timeout == 45_000
        assert fail_on_status_code is False
        return FakePutuoApiResponse(self.payload)


class FakePutuoApiSafety:
    async def before_request(self):
        return None

    def after_request(self, *_args, **_kwargs):
        return None


@pytest.mark.asyncio
async def test_putuo_api_uses_page_no_and_accepts_exact_last_page_count():
    payload = {
        "data": {
            "list": [{"id": 16, "doc_flag": "1"}],
            "pageNo": 2,
            "totalPage": 2,
            "totalCount": 16,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_government"])
    request = FakePutuoApiRequest(payload)
    collector.context = type("Context", (), {"request": request})()

    records = await collector._fetch_page(2)

    assert records == [{"id": 16, "doc_flag": "1"}]
    assert request.data["pageNo"] == 2
    assert request.data["pageSize"] == 15
    assert request.data["orderFields"] == ["display_date"]
    assert request.data["orderTypes"] == ["desc"]
    assert request.data["docFlag"] == "1"
    assert "pageNum" not in request.data
    assert await collector.estimated_total() == 16


@pytest.mark.asyncio
async def test_putuo_api_rejects_response_page_mismatch():
    payload = {
        "data": {
            "list": [{"id": 1, "doc_flag": "1"}],
            "pageNo": 1,
            "totalPage": 2,
            "totalCount": 16,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_government"])
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()

    with pytest.raises(SafetyPause, match="页码校验失败"):
        await collector._fetch_page(2)


@pytest.mark.asyncio
async def test_putuo_api_requests_doc_flag_filter_for_policy_files():
    payload = {
        "data": {
            "list": [{"id": 1, "doc_flag": "1", "title": "政策文件", "url": "/a.html"}],
            "pageNo": 1,
            "totalPage": 1,
            "totalCount": 1,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"])
    request = FakePutuoApiRequest(payload)
    collector.context = type("Context", (), {"request": request})()

    records = await collector._fetch_page(1)

    assert request.data["docFlag"] == "1"
    assert request.data["channelList"] == ["6"]
    assert request.data["pageNo"] == 1
    assert request.data["pageSize"] == 15
    assert request.data["orderFields"] == ["display_date"]
    assert request.data["orderTypes"] == ["desc"]
    assert records == payload["data"]["list"]


@pytest.mark.asyncio
async def test_putuo_api_accepts_all_doc_flag_one_records():
    payload = {
        "data": {
            "list": [
                {"id": 144800, "doc_flag": "1", "title": "文件甲"},
                {"id": 144801, "doc_flag": "1", "title": "文件乙"},
            ],
            "pageNo": 1,
            "totalPage": 1,
            "totalCount": 2,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_government"])
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()

    records = await collector._fetch_page(1)
    assert [item["id"] for item in records] == [144800, 144801]


@pytest.mark.asyncio
async def test_putuo_api_rejects_non_policy_doc_flag_with_filter_failure():
    payload = {
        "data": {
            "list": [
                {
                    "id": 144838,
                    "doc_flag": "0",
                    "channel_id": "3390",
                    "title": "建设项目环境影响登记表备案信息公开",
                    "url": "https://beian.china-eia.com/f/announcement/announcementShow",
                }
            ],
            "pageNo": 1,
            "totalPage": 1,
            "totalCount": 1,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"])
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()

    with pytest.raises(SafetyPause, match="政策文件过滤失效") as exc_info:
        await collector._fetch_page(1)
    message = str(exc_info.value)
    assert "非文件记录" in message
    assert "page_number=1" in message
    assert "id=144838" in message
    assert "channel_id=3390" in message
    assert "doc_flag='0'" in message


@pytest.mark.asyncio
async def test_putuo_api_skips_single_non_policy_record_and_keeps_scanning():
    """单条 doc_flag!=1 混进列表时跳过它继续扫，不再把整轮扫描停在路上。"""
    payload = {
        "data": {
            "list": [
                {"id": 1, "doc_flag": "1", "title": "文件甲", "url": "/a1.html"},
                {"id": 144838, "doc_flag": "0", "channel_id": "3390", "title": "环评备案", "url": "/a2.html"},
                {"id": 3, "doc_flag": "1", "title": "文件乙", "url": "/a3.html"},
            ],
            "pageNo": 1,
            "totalPage": 1,
            "totalCount": 3,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"])
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()

    records = await collector._fetch_page(1)

    assert [item["id"] for item in records] == [1, 3]
    anomalies = collector.drain_list_anomalies()
    assert len(anomalies) == 1
    assert anomalies[0]["record_id"] == 144838
    assert anomalies[0]["doc_flag"] == "0"
    assert "非文件记录" in anomalies[0]["message"]


@pytest.mark.asyncio
async def test_putuo_list_page_skips_foreign_detail_domain_record():
    payload = {
        "data": {
            "list": [
                {"id": 1, "doc_flag": "1", "title": "政策文件", "url": "/a1.html"},
                {
                    "id": 2,
                    "doc_flag": "1",
                    "title": "建设项目环境影响登记表备案系统",
                    "url": "https://beian.china-eia.com/f/announcement/announcementShow",
                },
            ],
            "pageNo": 1,
            "totalPage": 1,
            "totalCount": 2,
        }
    }
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"])
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()

    items = await collector.fetch_list_page(1)

    assert [item.url for item in items] == ["https://www.shpt.gov.cn/a1.html"]
    anomalies = collector.drain_list_anomalies()
    assert len(anomalies) == 1
    assert anomalies[0]["url"] == "https://beian.china-eia.com/f/announcement/announcementShow"
    assert "异常详情域名" in anomalies[0]["message"]


def test_putuo_list_item_rejects_external_detail_domain():
    with pytest.raises(SafetyPause, match="异常详情域名"):
        putuo_list_item_from_api(
            {
                "title": "建设项目环境影响登记表备案系统",
                "url": "https://beian.china-eia.com/",
                "display_date": "2026-07-03",
                "doc_flag": "0",
            },
            1,
            0,
        )


@pytest.mark.asyncio

@pytest.mark.asyncio
async def test_putuo_uncapped_pagination_still_strict():
    payload = {
        "data": {
            "list": [{"id": i, "doc_flag": "1", "title": f"t{i}", "url": f"/a{i}.html"} for i in range(1, 3)],
            "pageNo": 2,
            "totalPage": 2,
            "totalCount": 17,
        }
    }
    # totalCount=17, pageSize=15 => page2 should have 2 rows. Not a cap.
    collector = PutuoDistrictCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_government"], page_size=15, api_total_cap=10_000,
    )
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()
    records = await collector._fetch_page(2)
    assert len(records) == 2
    assert collector.capped_pagination_active is False


@pytest.mark.asyncio
async def test_putuo_capped_last_page_overflow_enters_capped_mode():
    # cap=10, page_size=3 => declared residual on last page is 1, but API returns 3.
    page_size = 3
    cap = 10
    declared_pages = 4  # ceil(10/3)=4, residual=1
    payload = {
        "data": {
            "list": [
                {"id": 100 + i, "doc_flag": "1", "title": f"t{i}", "url": f"/p4-{i}.html"}
                for i in range(3)
            ],
            "pageNo": 4,
            "totalPage": declared_pages,
            "totalCount": cap,
        }
    }
    collector = PutuoDistrictCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"],
        page_size=page_size, api_total_cap=cap,
    )
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()
    records = await collector._fetch_page(4)
    assert len(records) == 3
    assert collector.capped_pagination_active is True


@pytest.mark.asyncio
async def test_putuo_bureau_last_page_overflow_at_20000_does_not_pause_job():
    """生产实测委办局(channel 6)：totalCount=20000、totalPage=1334，第 1334 页仍返回整页。

    旧代码只认 10000 这一个截断上限，所以这里被判成条数异常，任务每次恢复都停在同一页等人工。
    """
    page_size = 15
    total_count = 20_000
    total_pages = 1_334  # ceil(20000/15)，推导末页应为 5 条
    payload = {
        "data": {
            "list": [
                {"id": 700_000 + i, "doc_flag": "1", "title": f"f{i}", "url": f"/f{i}.html"}
                for i in range(page_size)
            ],
            "pageNo": total_pages,
            "totalPage": total_pages,
            "totalCount": total_count,
        }
    }
    collector = PutuoDistrictCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"], page_size=page_size,
    )
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()

    records = await collector._fetch_page(total_pages)

    assert len(records) == page_size
    assert collector.capped_pagination_active is True


def test_putuo_truncation_accepts_every_round_cap_not_just_10000():
    collector = PutuoDistrictCollector(None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"])
    assert collector.is_truncated_total(10_000) is True
    assert collector.is_truncated_total(20_000) is True
    assert collector.is_truncated_total(1_447) is False
    assert collector.is_truncated_total(0) is False


@pytest.mark.asyncio
async def test_putuo_capped_mode_continues_past_declared_page_with_fixed_response_page():
    page_size = 3
    cap = 10
    pages = {
        1: {
            "list": [{"id": i, "doc_flag": "1", "title": f"p1-{i}", "url": f"/p1-{i}.html"} for i in range(1, 4)],
            "pageNo": 1, "totalPage": 4, "totalCount": cap,
        },
        2: {
            "list": [{"id": i, "doc_flag": "1", "title": f"p2-{i}", "url": f"/p2-{i}.html"} for i in range(4, 7)],
            "pageNo": 2, "totalPage": 4, "totalCount": cap,
        },
        3: {
            "list": [{"id": i, "doc_flag": "1", "title": f"p3-{i}", "url": f"/p3-{i}.html"} for i in range(7, 10)],
            "pageNo": 3, "totalPage": 4, "totalCount": cap,
        },
        4: {
            "list": [{"id": i, "doc_flag": "1", "title": f"p4-{i}", "url": f"/p4-{i}.html"} for i in range(10, 13)],
            "pageNo": 4, "totalPage": 4, "totalCount": cap,
        },
        5: {
            "list": [{"id": i, "doc_flag": "1", "title": f"p5-{i}", "url": f"/p5-{i}.html"} for i in range(13, 16)],
            "pageNo": 4, "totalPage": 4, "totalCount": cap,  # response page stuck at declared last
        },
        6: {
            "list": [{"id": i, "doc_flag": "1", "title": f"p6-{i}", "url": f"/p6-{i}.html"} for i in range(16, 18)],
            "pageNo": 4, "totalPage": 4, "totalCount": cap,
        },
        7: {
            "list": [],
            "pageNo": 0, "totalPage": 0, "totalCount": 0,
        },
    }

    class MultiPageRequest:
        def __init__(self):
            self.calls = []

        async def post(self, _url, *, data, timeout, fail_on_status_code):
            self.calls.append(dict(data))
            page_no = int(data["pageNo"])
            return FakePutuoApiResponse({"data": pages[page_no]})

    class PageCollector(PutuoDistrictCollector):
        async def safe_goto(self, page, url):
            return None

    collector = PageCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"],
        page_size=page_size, api_total_cap=cap, capped_max_extra_pages=20,
    )
    collector.page = object()
    collector.context = type("Context", (), {"request": MultiPageRequest()})()

    items = []
    async for item in collector.iter_items("普陀区"):
        items.append(item)

    assert collector.capped_pagination_active is True
    assert collector.capped_pagination_resolved is True
    assert len(items) == 17
    assert [item.page_number for item in items[-5:]] == [5, 5, 5, 6, 6]
    assert await collector.estimated_total() == 17
    # page 5 request kept requested pageNo=5 even if response said 4
    requested_pages = [call["pageNo"] for call in collector.context.request.calls]
    assert 5 in requested_pages and 6 in requested_pages and 7 in requested_pages


@pytest.mark.asyncio
async def test_putuo_capped_mode_ends_on_repeated_page_without_pausing():
    page_size = 2
    cap = 4
    repeated = {
        "list": [
            {"id": 90, "doc_flag": "1", "title": "r1", "url": "/r1.html"},
            {"id": 91, "doc_flag": "1", "title": "r2", "url": "/r2.html"},
        ],
        "pageNo": 2, "totalPage": 2, "totalCount": cap,
    }
    pages = {
        1: {
            "list": [
                {"id": 1, "doc_flag": "1", "title": "a", "url": "/a.html"},
                {"id": 2, "doc_flag": "1", "title": "b", "url": "/b.html"},
            ],
            "pageNo": 1, "totalPage": 2, "totalCount": cap,
        },
        2: {
            "list": [
                {"id": 3, "doc_flag": "1", "title": "c", "url": "/c.html"},
                {"id": 4, "doc_flag": "1", "title": "d", "url": "/d.html"},
            ],
            "pageNo": 2, "totalPage": 2, "totalCount": cap,
        },
        3: repeated,
        4: repeated,
    }

    class MultiPageRequest:
        def __init__(self):
            self.calls = []

        async def post(self, _url, *, data, timeout, fail_on_status_code):
            self.calls.append(int(data["pageNo"]))
            return FakePutuoApiResponse({"data": pages[int(data["pageNo"])]})

    class PageCollector(PutuoDistrictCollector):
        async def safe_goto(self, page, url):
            return None

    collector = PageCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"],
        page_size=page_size, api_total_cap=cap, capped_max_extra_pages=20,
    )
    collector.page = object()
    request = MultiPageRequest()
    collector.context = type("Context", (), {"request": request})()

    items = []
    async for item in collector.iter_items("普陀区"):
        items.append(item)

    # 尾页被重复回来时按「扫完」收尾：不再抛 SafetyPause 把人叫来点恢复。
    # 第 3 页那两条是新记录（截断后官网仍往后发），第 4 页整页重复才算终点。
    assert len(items) == 6
    assert collector.capped_pagination_active is True
    assert collector.capped_pagination_resolved is True
    assert request.calls == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_putuo_capped_mode_rejects_doc_flag_zero():
    payload = {
        "data": {
            "list": [{"id": 1, "doc_flag": "0", "title": "x", "url": "/x.html"}],
            "pageNo": 1, "totalPage": 1, "totalCount": 10,
        }
    }
    collector = PutuoDistrictCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"],
        page_size=3, api_total_cap=10,
    )
    collector.context = type("Context", (), {"request": FakePutuoApiRequest(payload)})()
    with pytest.raises(SafetyPause, match="政策文件过滤失效"):
        await collector._fetch_page(1)


@pytest.mark.asyncio
async def test_putuo_capped_resume_keeps_request_page_cursor():
    page_size = 2
    cap = 4
    pages = {
        1: {
            "list": [
                {"id": 1, "doc_flag": "1", "title": "a", "url": "/a.html"},
                {"id": 2, "doc_flag": "1", "title": "b", "url": "/b.html"},
            ],
            "pageNo": 1, "totalPage": 2, "totalCount": cap,
        },
        2: {
            "list": [
                {"id": 3, "doc_flag": "1", "title": "c", "url": "/c.html"},
                {"id": 4, "doc_flag": "1", "title": "d", "url": "/d.html"},
            ],
            "pageNo": 2, "totalPage": 2, "totalCount": cap,
        },
        3: {
            "list": [
                {"id": 5, "doc_flag": "1", "title": "e", "url": "/e.html"},
                {"id": 6, "doc_flag": "1", "title": "f", "url": "/f.html"},
            ],
            "pageNo": 2, "totalPage": 2, "totalCount": cap,
        },
        4: {"list": [], "pageNo": 0, "totalPage": 0, "totalCount": 0},
    }

    class MultiPageRequest:
        def __init__(self):
            self.calls = []

        async def post(self, _url, *, data, timeout, fail_on_status_code):
            self.calls.append(int(data["pageNo"]))
            return FakePutuoApiResponse({"data": pages[int(data["pageNo"])]})

    class PageCollector(PutuoDistrictCollector):
        async def safe_goto(self, page, url):
            return None

    collector = PageCollector(
        None, FakePutuoApiSafety(), SCAN_TARGETS["putuo_bureaus"],
        page_size=page_size, api_total_cap=cap, capped_max_extra_pages=20,
    )
    collector.page = object()
    request = MultiPageRequest()
    collector.context = type("Context", (), {"request": request})()
    collector.note_resume_examined(4)  # finished pages 1-2

    items = []
    async for item in collector.iter_items("普陀区", start_page=3, start_item_index=-1):
        items.append((item.page_number, item.item_index, item.title))

    assert items == [(3, 0, "e"), (3, 1, "f")]
    assert collector.capped_pagination_resolved is True
    assert await collector.estimated_total() == 6  # 4 resumed + 2 new
    assert 3 in request.calls


def test_putuo_list_item_still_rejects_external_domain_in_capped_payload():
    with pytest.raises(SafetyPause, match="异常详情域名"):
        putuo_list_item_from_api(
            {
                "title": "环评",
                "url": "https://beian.china-eia.com/",
                "doc_flag": "1",
            },
            5,
            0,
        )


async def test_putuo_detail_marks_missing_and_invalid_header_fields_without_dropping_record():
    detail = await PutuoDistrictCollector(None, None, SCAN_TARGETS["putuo_government"])._parse_putuo_detail(
        PutuoDetailPage(
            """索引号：SY310107202603028
主题分类：土地
公开属性：主动公开
成文日期：2026年13月40日
发文字号：普府〔2026〕54号
发布日期：
公开主体：上海市普陀区人民政府"""
        ),
        "后备标题",
    )
    assert detail.record is not None
    assert detail.missing_fields == ["发布日期"]
    assert detail.invalid_fields == ["成文日期（格式无效）"]


@pytest.mark.asyncio
async def test_putuo_detail_without_header_is_passed_without_record():
    detail = await PutuoDistrictCollector(None, None, SCAN_TARGETS["putuo_government"])._parse_putuo_detail(
        PutuoDetailPage("这是没有七项元数据表头的普通信息页面。"), "后备标题"
    )
    assert detail.header_detected is False
    assert detail.record is None


class FakeLocator:
    def __init__(self, text="", count=1, items=None, children=None):
        self.text = text
        self._count = count
        self.items = items or []
        self.children = children

    async def count(self):
        return self._count

    async def all(self):
        return [] if not self._count else list(getattr(self, "children", None) or [self])

    async def inner_text(self):
        return self.text

    @property
    def first(self):
        return self

    def locator(self, _selector):
        return self

    async def evaluate_all(self, _expression):
        return self.items


class FakeDetailPage:
    url = "https://www.shanghai.gov.cn/zhengce/detail?businessId=0075204477&siteId=0075"

    def __init__(self, text):
        self.text = text

    def locator(self, selector):
        if selector == "main":
            return FakeLocator(self.text)
        if selector == "h1":
            return FakeLocator("测试政策标题")
        if selector in {DETAIL_LINK_AREA_SELECTORS[0][1], DETAIL_BODY_TEXT_SELECTOR}:
            return FakeLocator(self.text, items=[
                {"text": "政策解读", "href": "https://www.shanghai.gov.cn/read/1"},
                {"text": "附件", "href": "https://www.shanghai.gov.cn/file/a.pdf"},
            ])
        return FakeLocator("", count=0)


@pytest.mark.asyncio
async def test_parse_complete_dynamic_detail_and_business_id():
    text = """测试政策标题
发文单位：上海市普陀区人民政府
发布日期：2026-07-03
文号：普府〔2026〕55号
正文内容
上海市普陀区人民政府
2026年7月3日"""
    record = await BrowserCollector(None, None)._parse_detail(FakeDetailPage(text), "普陀区", "后备标题")
    assert record.source_id == "0075204477"
    assert record.issuing_agency == "上海市普陀区人民政府"
    assert record.page_document_number == "普府〔2026〕55号"
    assert record.published_date == record.authored_date == date(2026, 7, 3)
    assert [link.kind for link in record.related_links] == ["政策解读", "附件"]
    assert [link.source_area for link in record.related_links] == ["详情页正文", "详情页正文"]


@pytest.mark.asyncio
async def test_detail_links_survive_decoy_container_and_site_specific_attach_box():
    """普陀真实事故：附件长在 `ul.attachments`／`#ivs_content` 里，而 `.content` 先命中一个空壳页头。

    老实现只取每个区域的第一个匹配容器，于是这些页面一条附件都记不上，
    报表里表现为「该文件有附件但从未检查」，不是「检查过且正常」。
    """
    class DecoyPage:
        url = "https://www.shpt.gov.cn/zhengwu/jyta-tcbzhzw/2025/83/195443.html"

        def locator(self, selector):
            if selector == DETAIL_LINK_AREA_SELECTORS[0][1]:
                return FakeLocator(children=[
                    # 排在前面的通用容器里没有附件（实测就是 div.google-content 这类空壳）
                    FakeLocator(items=[]),
                    FakeLocator(items=[{
                        "text": "附件：办理结果",
                        "href": "https://www.shpt.gov.cn/zhengwu/jyta-tcbzhzw/2025/83/195443/a.pdf",
                    }]),
                ])
            return FakeLocator("", count=0)

    links = await BrowserCollector(None, None)._extract_detail_links(DecoyPage(), DecoyPage.url)
    assert [link.url for link in links] == [
        "https://www.shpt.gov.cn/zhengwu/jyta-tcbzhzw/2025/83/195443/a.pdf"
    ]
    assert links[0].source_area == "详情页正文"


@pytest.mark.asyncio
async def test_detail_links_do_not_duplicate_across_overlapping_containers():
    """同一附件被嵌套容器重复命中时只能记一条，否则链接检查量会虚高。"""
    inner = FakeLocator(items=[{"text": "附件表", "href": "https://x.test/b.xlsx"}])

    class NestedPage:
        url = "https://x.test/p.html"

        def locator(self, selector):
            if selector == DETAIL_LINK_AREA_SELECTORS[0][1]:
                outer = FakeLocator(items=[{"text": "附件表", "href": "https://x.test/b.xlsx"}])
                outer.children = [outer, inner]
                return outer
            return FakeLocator("", count=0)

    links = await BrowserCollector(None, None)._extract_detail_links(NestedPage(), NestedPage.url)
    assert len(links) == 1


@pytest.mark.asyncio
async def test_detail_controls_use_section_heading_and_attachment_url_for_classification():
    links = await BrowserCollector(None, None)._extract_visible_links_from_locator(
        FakeLocator(items=[
            {
                "index": 0,
                "text": "视频解读：《政策公开讲》政策引路",
                "context": "政策解读",
                "href": "",
            },
            {
                "index": 1,
                "text": "附件1《申报指南》.pdf",
                "context": "相关附件",
                "href": "https://www.shanghai.gov.cn/gwk/resource/file?filename=guide.pdf",
            },
        ]),
        "https://www.shanghai.gov.cn/detail",
        "详情页侧栏",
    )
    assert [(link.kind, link.link_text, link.element_index) for link in links] == [
        ("政策解读", "视频解读：《政策公开讲》政策引路", 0),
        ("附件", "附件1《申报指南》.pdf", 1),
    ]


class FakeListTrigger:
    def __init__(self, page, kind):
        self.page = page
        self.kind = kind
        self.click_count = 0

    async def is_visible(self):
        return True

    async def get_attribute(self, name):
        return self.kind if name == "alt" else None

    async def scroll_into_view_if_needed(self, **_kwargs):
        return None

    async def click(self, **_kwargs):
        self.click_count += 1
        self.page.current_kind = self.kind
        self.page.popover_open = True


class FakeTriggerLocator:
    def __init__(self, triggers):
        self.triggers = triggers

    async def count(self):
        return len(self.triggers)

    def nth(self, index):
        return self.triggers[index]


class FakePopoverItem:
    def __init__(self, page, index):
        self.page = page
        self.index = index

    async def inner_text(self):
        return self.page.items[self.page.current_kind][self.index]

    async def is_visible(self):
        return self.page.popover_open

    async def wait_for(self, **_kwargs):
        if not self.page.popover_open:
            raise PlaywrightTimeout("popover is hidden")


class FakePopoverLocator:
    def __init__(self, page):
        self.page = page

    async def count(self):
        if not self.page.popover_open or not self.page.current_kind:
            return 0
        return len(self.page.items[self.page.current_kind])

    @property
    def first(self):
        return self.nth(0)

    def nth(self, index):
        return FakePopoverItem(self.page, index)


class FakeKeyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, _key):
        self.page.popover_open = False


class FakePopoverPage:
    def __init__(self):
        self.items = {
            "政策解读": ["视频解读一", "图文解读二"],
            "阅办联动": ["服务业发展引导资金申报"],
        }
        self.current_kind = ""
        self.popover_open = False
        self.keyboard = FakeKeyboard(self)
        self.triggers = [FakeListTrigger(self, kind) for kind in self.items]

    def locator(self, _selector):
        return FakePopoverLocator(self)

    async def wait_for_timeout(self, _milliseconds):
        return None


class FakeListContainer:
    def __init__(self, page):
        self.page = page

    def locator(self, _selector):
        return FakeTriggerLocator(self.page.triggers)


@pytest.mark.asyncio
async def test_list_related_icons_expand_popover_and_check_each_visible_item():
    page = FakePopoverPage()
    collector = BrowserCollector(None, None)

    async def fake_check(_page, _locator, related):
        # 真实 Ant Popover 在打开新标签后可能仍保持可见，下一类图标必须主动切换。
        page.popover_open = True
        slug = f"{related.kind}-{related.link_text}"
        url = f"https://www.shanghai.gov.cn/checked/{slug}"
        return {
            "kind": related.kind,
            "url": url,
            "final_url": url,
            "result": "ok",
            "error_type": "",
        }

    collector._check_related_click = fake_check
    links = await collector._extract_and_check_list_popovers(
        page,
        FakeListContainer(page),
        "https://www.shanghai.gov.cn/zhengce/more?siteId=all",
    )

    assert [(link.kind, link.link_text) for link in links] == [
        ("政策解读", "视频解读一"),
        ("政策解读", "图文解读二"),
        ("阅办联动", "服务业发展引导资金申报"),
    ]
    assert all(link.url.startswith("https://www.shanghai.gov.cn/checked/") for link in links)
    assert all(link.check_result["result"] == "ok" for link in links)
    assert [trigger.click_count for trigger in page.triggers] == [2, 1]


def test_attachment_payload_validation_detects_common_bad_files():
    assert attachment_payload_error("https://example.test/a.pdf", "application/pdf", b"%PDF-1.7")[0] == ""
    assert attachment_payload_error("https://example.test/a.pdf", "text/html", b"<html>error</html>")[0] == "html_error"
    assert attachment_payload_error("https://example.test/a.pdf", "application/pdf", b"not a pdf")[0] == "invalid_pdf"
    assert attachment_payload_error("https://example.test/a.docx", "", b"not a zip")[0] == "invalid_office_file"


@pytest.mark.parametrize(
    ("url", "payload", "expected"),
    [
        ("https://example.test/a.pdf", b"%PDF-1.7 body", ""),
        ("https://example.test/a.doc", b"\xd0\xcf\x11\xe0\x00\x00", ""),
        ("https://example.test/a.docx", b"PK\x03\x04body", ""),
        # 生产实测的 7 条假阳性全是这一类：文件合法，只是和后缀不一致，不该报"附件失效"
        ("https://example.test/a.doc", b"PK\x03\x04body", "attachment_type_mismatch"),
        ("https://example.test/a.docx", b"\xd0\xcf\x11\xe0\x00\x00", "attachment_type_mismatch"),
        ("https://example.test/a.doc", b"%PDF-1.7 body", "attachment_type_mismatch"),
        # 没有已知类型可比：不做判定
        ("https://example.test/a.zip", b"whatever", ""),
    ],
    ids=["pdf-ok", "doc-ok", "docx-ok", "doc-holds-docx", "docx-holds-doc", "doc-holds-pdf", "unmapped-suffix"],
)
def test_attachment_type_mismatch_is_not_reported_as_broken(url, payload, expected):
    error_type, evidence = attachment_payload_error(url, "", payload)
    assert error_type == expected
    if expected == "attachment_type_mismatch":
        assert "可下载" in evidence


@pytest.mark.asyncio
async def test_download_with_valid_but_mismatched_body_goes_to_manual_review(tmp_path):
    """_classify_download 不能把"类型与后缀不符"写成 broken：那会进客户可见的外链问题表。"""
    collector = BrowserCollector(None, SafetyController(SafetyConfig()))
    related = RelatedLink(kind="附件", url="https://example.test/a.doc", source_area="详情页正文")
    file_path = tmp_path / "a.doc"
    file_path.write_bytes(b"PK\x03\x04docx-bytes")
    download = FakeDownload("https://example.test/a.doc", str(file_path))

    result = await collector._classify_download(download, related)

    assert result["result"] == "review_required"
    assert result["error_type"] == "attachment_type_mismatch"
    assert result["review_status"] == "manual_review"


class FakeDownload:
    def __init__(self, url, path, failure=None):
        self.url = url
        self._path = path
        self._failure = failure

    async def failure(self):
        return self._failure

    async def path(self):
        return str(self._path)


@pytest.mark.asyncio
async def test_downloaded_attachment_html_error_is_broken(tmp_path):
    downloaded = tmp_path / "bad.pdf"
    downloaded.write_bytes(b"<html>not a file</html>")
    related = RelatedLink("附件", "https://example.test/bad.pdf", source_area="详情页正文", link_text="附件")
    result = await BrowserCollector(None, None)._classify_download(
        FakeDownload("https://example.test/bad.pdf", downloaded),
        related,
    )
    assert result["result"] == "broken"
    assert result["error_type"] == "html_error"
    assert result["source_area"] == "详情页正文"


class FakeClickRoute:
    def __init__(self, url, resource_type="document"):
        self.request = type("Request", (), {"resource_type": resource_type, "url": url})()
        self.continued = False
        self.aborted = False

    async def continue_(self):
        self.continued = True

    async def abort(self, _error_code=None):
        self.aborted = True


class FakeClickContext:
    def __init__(self):
        self.handler = None
        self.unrouted = False
        self.routes = []

    def on(self, *_args):
        return None

    def remove_listener(self, *_args):
        return None

    async def route(self, pattern, handler):
        assert pattern == "**/*"
        self.handler = handler

    async def unroute(self, pattern, handler):
        assert pattern == "**/*"
        assert handler is self.handler
        self.unrouted = True

    async def wait_for_event(self, *_args, **_kwargs):
        raise PlaywrightTimeout("no popup")


class FakeClickPage:
    url = "https://www.shanghai.gov.cn/zhengce/detail"

    async def wait_for_event(self, *_args, **_kwargs):
        raise PlaywrightTimeout("no download")

    async def wait_for_timeout(self, _milliseconds):
        return None


class FakeClickLocator:
    def __init__(self, context):
        self.context = context

    async def scroll_into_view_if_needed(self, **_kwargs):
        return None

    async def click(self, **_kwargs):
        for url, resource_type in (
            ("https://1.1.1.1/start", "document"),
            ("http://127.0.0.1/private", "fetch"),
        ):
            route = FakeClickRoute(url, resource_type)
            self.context.routes.append(route)
            await self.context.handler(route)


@pytest.mark.asyncio
async def test_browser_click_blocks_private_redirect_before_request():
    context = FakeClickContext()
    collector = BrowserCollector(None, FakePutuoApiSafety())
    collector.context = context
    related = RelatedLink(
        "阅办联动", "", source_area="列表页", link_text="在线办理",
        source_page_url="https://www.shanghai.gov.cn/zhengce/more",
    )

    result = await collector._check_related_click(
        FakeClickPage(), FakeClickLocator(context), related
    )

    assert result["result"] == "error"
    assert result["error_type"] == "unsafe_destination"
    assert context.routes[0].continued is True
    assert context.routes[0].aborted is False
    assert context.routes[1].continued is False
    assert context.routes[1].aborted is True
    assert context.unrouted is True
    # JS 触发的阅办链接 related.url 是空的，被拦下的地址必须落到 url 字段，
    # 否则客户看到的是一行没有链接地址的问题。
    assert result["url"] == "http://127.0.0.1/private", result
    assert result["final_url"] == "http://127.0.0.1/private", result


class FakePortLocator(FakeClickLocator):
    async def click(self, **_kwargs):
        route = FakeClickRoute("https://cmone.shcm.gov.cn:8085/epoint-web-zwdt/cmzwdt", "document")
        self.context.routes.append(route)
        await self.context.handler(route)


@pytest.mark.asyncio
async def test_nonstandard_port_link_is_blocked_and_still_recorded_with_its_url():
    """生产实况：4 条 unsafe_destination 的 original_url 是空的，问题表里看不出是哪个链接。"""
    context = FakeClickContext()
    collector = BrowserCollector(None, FakePutuoApiSafety())
    collector.context = context
    related = RelatedLink(
        "阅办联动", "", source_area="列表页", link_text="崇明区一件事专窗",
        source_page_url="https://www.shanghai.gov.cn/zhengce/more?level=district&siteId=all",
    )

    result = await collector._check_related_click(FakeClickPage(), FakePortLocator(context), related)

    assert result["error_type"] == "unsafe_destination"
    assert "8085" in result["url"] and result["url"].startswith("https://cmone.shcm.gov.cn")


@pytest.mark.asyncio
async def test_missing_dynamic_metadata_pauses_instead_of_saving_empty_record():
    with pytest.raises(SafetyPause, match="缺少发文机构或发布日期"):
        await BrowserCollector(None, None)._parse_detail(FakeDetailPage("只有页头和页脚"), "普陀区", "后备标题")


@pytest.mark.asyncio
async def test_detail_prefers_agency_signature_over_attachment_effective_date():
    text = """发文单位：上海市崇明区烟草专卖局
发布日期：2026-06-11
正文
上海市崇明区烟草专卖局
2026年5月29日
附件规定自2026年7月1日起施行"""
    record = await BrowserCollector(None, None)._parse_detail(FakeDetailPage(text), "崇明区", "后备标题")
    assert record.authored_date == date(2026, 5, 29)


@pytest.mark.asyncio
async def test_browser_context_uses_desktop_chrome_user_agent():
    """上海政策文件库对 Playwright 默认 UA 里的 HeadlessChrome 直接返回 403。"""
    class FakeContext:
        async def new_page(self):
            return object()

        async def close(self):
            pass

    class FakeBrowser:
        version = "139.0.7258.5"

        def __init__(self):
            self.kwargs = None

        async def new_context(self, **kwargs):
            self.kwargs = kwargs
            return FakeContext()

    browser = FakeBrowser()
    async with BrowserCollector(browser, None):
        pass

    ua = browser.kwargs["user_agent"]
    assert "HeadlessChrome" not in ua
    assert "Chrome/139.0.0.0" in ua

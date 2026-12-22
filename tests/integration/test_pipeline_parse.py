import asyncio

from src.parsers import (
    _parse_search_results_json,
    _parse_user_items_data,
    calculate_reputation_from_ratings,
    parse_ratings_data,
    parse_user_head_data,
)


def test_parse_search_results(load_json_fixture):
    raw = load_json_fixture("search_results.json")
    items = asyncio.run(_parse_search_results_json(raw, source="search"))
    assert len(items) == 1
    item = items[0]
    assert item["商品标题"] == "Sony A7M4 Body"
    assert item["当前售价"].startswith("¥")
    assert "包邮" in item["商品标签"]
    assert "验货宝" in item["商品标签"]
    assert item["商品链接"].startswith("https://www.goofish.com/")


def test_parse_search_results_prefers_fish_tags_r3_want_count():
    raw = {
        "data": {
            "resultList": [
                {
                    "data": {
                        "item": {
                            "main": {
                                "targetUrl": "fleamarket://item?id=9001",
                                "clickParam": {
                                    "args": {
                                        "publishTime": "1734768000000",
                                        "wantNum": "0",
                                    }
                                },
                                "exContent": {
                                    "itemId": "9001",
                                    "title": "大疆 Pocket 3 个人自用",
                                    "price": [{"text": "¥"}, {"text": "2680"}],
                                    "area": "上海",
                                    "userNickName": "个人卖家",
                                    "fishTags": {
                                        "r3": {
                                            "tagList": [
                                                {
                                                    "data": {
                                                        "labelId": "9",
                                                        "type": "text",
                                                        "content": "25人想要",
                                                    }
                                                }
                                            ]
                                        }
                                    },
                                },
                            }
                        }
                    }
                },
                {
                    "data": {
                        "item": {
                            "main": {
                                "targetUrl": "fleamarket://item?id=9002",
                                "clickParam": {
                                    "args": {
                                        "publishTime": "1734768000000",
                                        "wantNum": "0",
                                    }
                                },
                                "exContent": {
                                    "itemId": "9002",
                                    "title": "大疆 Pocket 3 热门",
                                    "price": [{"text": "¥"}, {"text": "2500"}],
                                    "area": "北京",
                                    "userNickName": "个人卖家2",
                                    "fishTags": {
                                        "r3": {
                                            "tagList": [
                                                {
                                                    "data": {
                                                        "labelId": "9",
                                                        "type": "text",
                                                        "content": "1.2万人想要",
                                                    }
                                                }
                                            ]
                                        }
                                    },
                                },
                            }
                        }
                    }
                },
                {
                    "data": {
                        "item": {
                            "main": {
                                "targetUrl": "fleamarket://item?id=9003",
                                "clickParam": {
                                    "args": {
                                        "publishTime": "1734768000000",
                                        "wantNum": "0",
                                    }
                                },
                                "exContent": {
                                    "itemId": "9003",
                                    "title": "大疆 Pocket 3 刚发布无想要标签",
                                    "price": [{"text": "¥"}, {"text": "2900"}],
                                    "area": "深圳",
                                    "userNickName": "个人卖家3",
                                    "fishTags": {},
                                },
                            }
                        }
                    }
                },
            ]
        }
    }
    items = asyncio.run(_parse_search_results_json(raw, source="第 1 页"))
    assert [i["“想要”人数"] for i in items] == [25, 12000, "0"]


def test_parse_user_head_and_items(load_json_fixture):
    head_json = load_json_fixture("user_head.json")
    items_json = load_json_fixture("user_items.json")

    head = asyncio.run(parse_user_head_data(head_json))
    assert head["卖家昵称"] == "seller_01"
    assert head["卖家收到的评价总数"] == 88

    items = asyncio.run(_parse_user_items_data(items_json))
    assert items[0]["商品状态"] == "在售"
    assert items[1]["商品状态"] == "已售"


def test_parse_ratings_and_reputation(load_json_fixture):
    ratings_json = load_json_fixture("ratings.json")
    ratings = asyncio.run(parse_ratings_data(ratings_json))
    assert ratings[0]["评价类型"] == "好评"

    reputation = asyncio.run(calculate_reputation_from_ratings(ratings_json))
    assert reputation["作为卖家的好评数"].startswith("1/")
    assert reputation["作为买家的好评数"].startswith("1/")

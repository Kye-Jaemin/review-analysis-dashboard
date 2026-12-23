"""Matching the LLM's category_path answer back to a Category row.

A miss here is silent: the review keeps its sentiment but loses its
category, so a tree whose answers don't round-trip looks like "the LLM
found almost nothing". Seen with nodes whose own name contains " > "
(e.g. a child of "사용성 UX/UI" literally named "웨어러블 연동 > 동기화"),
where the model tends to answer with the name alone.
"""
from types import SimpleNamespace as NS

from app.services.analyzer import _find_leaf_by_path


def _rows():
    root = NS(id=1, parent_id=None, name="사용성 UX/UI", path="사용성 UX/UI")
    names = [
        "앱 구조 > 홈 화면",
        "웨어러블 연동 > 동기화",
        "웨어러블 연동 > 연결 과정",
        "일반 사용성 > 성능·안정성",
    ]
    return [root] + [
        NS(id=10 + i, parent_id=1, name=n, path=f"사용성 UX/UI > {n}")
        for i, n in enumerate(names)
    ]


def _name(path):
    m = _find_leaf_by_path(_rows(), path)
    return m.name if m else None


def test_full_path_still_matches():
    assert _name("사용성 UX/UI > 웨어러블 연동 > 동기화") == "웨어러블 연동 > 동기화"


def test_answer_without_root_matches():
    assert _name("웨어러블 연동 > 동기화") == "웨어러블 연동 > 동기화"
    assert _name("일반 사용성 > 성능·안정성") == "일반 사용성 > 성능·안정성"


def test_answer_skipping_a_level_or_last_segment_only_matches_when_unique():
    assert _name("사용성 UX/UI > 동기화") == "웨어러블 연동 > 동기화"
    assert _name("홈 화면") == "앱 구조 > 홈 화면"


def test_spacing_case_and_dot_variants_are_tolerated():
    assert _name("사용성 ux/ui>웨어러블 연동  >  동기화") == "웨어러블 연동 > 동기화"
    assert _name("일반 사용성 > 성능ㆍ안정성") == "일반 사용성 > 성능·안정성"


def test_ambiguous_tail_does_not_guess():
    rows = _rows() + [NS(id=99, parent_id=1, name="기능별 사용 > 동기화", path="사용성 UX/UI > 기능별 사용 > 동기화")]
    assert _find_leaf_by_path(rows, "동기화") is None
    assert _find_leaf_by_path(rows, "웨어러블 연동 > 동기화").id == 11


def test_unknown_path_is_none():
    assert _name("전혀 없는 카테고리") is None
    assert _name("") is None

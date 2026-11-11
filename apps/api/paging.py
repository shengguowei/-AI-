"""分页参数依赖。

`page_size` 默认 0（不分页），是给既有前端页面的兼容开关：
它们现在拿到的仍是全量 items，只是 meta 里多了一个 pagination 块。
前端要翻页时传 `page_size=50&page=2` 即可，不需要后端改默认值再灰度。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Query

from core.paging import MAX_PAGE_SIZE, PageParams


def page_params(
    page: int = Query(1, ge=1, description="页码，从 1 开始"),
    page_size: int = Query(
        0,
        ge=0,
        le=MAX_PAGE_SIZE,
        description=f"每页条数，上限 {MAX_PAGE_SIZE}；0 表示不分页（兼容旧行为）",
    ),
) -> PageParams:
    return PageParams(page=page, page_size=page_size)


PageQ = Annotated[PageParams, Depends(page_params)]

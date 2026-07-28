import shutil
import time
import uuid
from pathlib import Path


class JmDownloadError(RuntimeError):
    pass


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def _build_html_client():
    try:
        from jmcomic import create_option_by_str
    except Exception as exc:
        raise JmDownloadError("缺少 jmcomic 依赖，无法访问 JM") from exc

    option = create_option_by_str(
        "\n".join(
            [
                "log: false",
                "client:",
                "  impl: html",
                "  retry_times: 3",
                "  postman:",
                "    meta_data:",
                "      proxies: system",
                "",
            ]
        )
    )
    return option.build_jm_client()


def _get_jm_constants():
    try:
        from jmcomic import JmMagicConstants
        return JmMagicConstants
    except Exception:
        return None


def _iter_id_title_tag(page_data):
    for album_id, title, tags in page_data.iter_id_title_tag():
        yield {
            "id": str(album_id),
            "title": str(title).strip(),
            "tags": [str(tag).strip() for tag in (tags or []) if str(tag).strip()],
        }


def _parse_count_text(value):
    if value is None:
        return 0
    text = str(value).strip().replace(",", "")
    if not text:
        return 0
    multiplier = 1
    lower = text.lower()
    if "m" in lower or "万" in text or "萬" in text:
        multiplier = 10000 if ("万" in text or "萬" in text) else 1000000
    elif "k" in lower or "千" in text:
        multiplier = 1000
    import re
    match = re.search(r"\d+(?:\.\d+)?", text)
    if not match:
        return 0
    return int(float(match.group(0)) * multiplier)


def _pick_detail_value(detail, *names):
    for name in names:
        if hasattr(detail, name):
            value = getattr(detail, name)
            if value not in (None, ""):
                return value
    if hasattr(detail, "__dict__"):
        for name in names:
            value = detail.__dict__.get(name)
            if value not in (None, ""):
                return value
    return None


def _validate_album_id(album_id: str) -> str:
    normalized = str(album_id or "").strip().upper().removeprefix("JM")
    if not normalized.isdigit() or not (1 <= len(normalized) <= 10):
        raise JmDownloadError("JM编号格式不正确")
    return normalized


def _natural_key(path: Path):
    import re

    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", str(path.relative_to(path.anchor)))
    ]


def _write_option_file(option_path: Path, image_dir: Path, image_threads: int, photo_threads: int) -> None:
    base_dir = str(image_dir).replace("\\", "/")
    option_path.write_text(
        "\n".join(
            [
                "log: false",
                "client:",
                "  impl: api",
                "  retry_times: 5",
                "  postman:",
                "    meta_data:",
                "      proxies: system",
                "download:",
                "  cache: true",
                "  image:",
                "    decode: true",
                "    suffix: .jpg",
                "  threading:",
                f"    image: {max(1, int(image_threads))}",
                f"    photo: {max(1, int(photo_threads))}",
                "dir_rule:",
                f'  base_dir: "{base_dir}"',
                '  rule: "Bd / Pindex"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def _list_downloaded_images(image_dir: Path):
    images = [
        path
        for path in image_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
    ]
    return sorted(images, key=_natural_key)


def _convert_images_with_pillow(images, converted_dir: Path):
    from PIL import Image

    converted_dir.mkdir(parents=True, exist_ok=True)
    converted = []
    for index, image_path in enumerate(images, start=1):
        output_path = converted_dir / f"{index:05d}.jpg"
        with Image.open(image_path) as image:
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            image.save(output_path, "JPEG", quality=92)
        converted.append(output_path)
    return converted


def _write_pdf(images, pdf_path: Path, task_dir: Path) -> None:
    import img2pdf

    try:
        pdf_path.write_bytes(img2pdf.convert([str(path) for path in images]))
        return
    except Exception:
        converted = _convert_images_with_pillow(images, task_dir / "_pdf_images")
        pdf_path.write_bytes(img2pdf.convert([str(path) for path in converted]))


def _notify_progress(progress_callback, stage: str, message: str = "", **extra) -> None:
    if not callable(progress_callback):
        return
    try:
        progress_callback(stage=stage, message=message, **extra)
    except Exception:
        pass


def download_album_as_pdf(
    album_id: str,
    work_root: str,
    max_pdf_mb: int = 100,
    image_threads: int = 8,
    photo_threads: int = 2,
    progress_callback=None,
):
    album_id = _validate_album_id(album_id)
    root = Path(work_root).expanduser().resolve()
    task_dir = root / f"JM{album_id}_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    image_dir = task_dir / "images"
    pdf_dir = task_dir / "pdf"
    option_path = task_dir / "option.yml"

    try:
        from jmcomic import create_option_by_file, download_album
    except Exception as exc:
        raise JmDownloadError("缺少 jmcomic 依赖，请先安装 requirements.txt 中的 jmcomic") from exc

    try:
        import img2pdf  # noqa: F401
    except Exception as exc:
        raise JmDownloadError("缺少 img2pdf 依赖，请先安装 requirements.txt 中的 img2pdf") from exc

    try:
        _notify_progress(progress_callback, "preparing", "正在准备下载目录")
        image_dir.mkdir(parents=True, exist_ok=True)
        pdf_dir.mkdir(parents=True, exist_ok=True)
        _write_option_file(option_path, image_dir, image_threads, photo_threads)

        _notify_progress(progress_callback, "downloading", "正在下载图片")
        option = create_option_by_file(str(option_path))
        download_album(album_id, option)

        images = _list_downloaded_images(image_dir)
        if not images:
            raise JmDownloadError(f"JM{album_id} 下载完成，但没有找到图片文件")

        _notify_progress(progress_callback, "images_ready", f"已下载 {len(images)} 张图片", image_count=len(images))
        pdf_path = pdf_dir / f"JM{album_id}.pdf"
        _notify_progress(progress_callback, "pdf", "正在生成 PDF", image_count=len(images))
        _write_pdf(images, pdf_path, task_dir)
        if not pdf_path.exists() or pdf_path.stat().st_size <= 0:
            raise JmDownloadError(f"JM{album_id} PDF 生成失败")

        max_bytes = max(1, int(max_pdf_mb)) * 1024 * 1024
        if pdf_path.stat().st_size > max_bytes:
            size_mb = pdf_path.stat().st_size / 1024 / 1024
            raise JmDownloadError(f"PDF 大小 {size_mb:.1f}MB，超过上限 {max_pdf_mb}MB")

        size_mb = pdf_path.stat().st_size / 1024 / 1024
        _notify_progress(progress_callback, "pdf_ready", f"PDF 已生成 {size_mb:.1f}MB", image_count=len(images), pdf_size_mb=round(size_mb, 1))
        return str(pdf_path), str(task_dir)
    except JmDownloadError:
        raise
    except Exception as exc:
        raise JmDownloadError(f"JM{album_id} 下载或生成 PDF 失败: {exc}") from exc


def cleanup_task_dir(task_dir: str) -> None:
    if not task_dir:
        return
    shutil.rmtree(task_dir, ignore_errors=True)


def fetch_ranking_recommendations(
    ranking: str = "day",
    page: int = 1,
    count: int = 5,
    category: str = "all",
):
    try:
        from jmcomic import create_option_by_str
    except Exception as exc:
        raise JmDownloadError("缺少 jmcomic 依赖，无法获取 JM 排行榜") from exc

    try:
        option = create_option_by_str(
            "\n".join(
                [
                    "log: false",
                    "client:",
                    "  impl: html",
                    "  retry_times: 3",
                    "  postman:",
                    "    meta_data:",
                    "      proxies: system",
                    "",
                ]
            )
        )
        client = option.build_jm_client()
        ranking_key = str(ranking or "day").strip().lower()
        if ranking_key in ("month", "monthly", "月", "月榜"):
            page_data = client.month_ranking(int(page), category=category)
            ranking_name = "月榜"
        elif ranking_key in ("week", "weekly", "周", "周榜"):
            page_data = client.week_ranking(int(page), category=category)
            ranking_name = "周榜"
        else:
            page_data = client.day_ranking(int(page), category=category)
            ranking_name = "日榜"

        results = []
        for album_id, title, tags in page_data.iter_id_title_tag():
            results.append(
                {
                    "id": str(album_id),
                    "title": str(title).strip(),
                    "tags": [str(tag).strip() for tag in (tags or []) if str(tag).strip()],
                    "ranking": ranking_name,
                }
            )
            if len(results) >= max(1, int(count)):
                break
        return results
    except JmDownloadError:
        raise
    except Exception as exc:
        raise JmDownloadError(f"获取 JM 排行榜失败: {exc}") from exc


def fetch_tag_recommendations(
    tag: str,
    sort_by: str = "view",
    count: int = 3,
    category: str = "all",
    time_range: str = "all",
    scan_limit: int = 18,
    page_limit: int = 2,
):
    tag = str(tag or "").strip()
    if not tag:
        raise JmDownloadError("请提供要搜索的 JM 标签")

    try:
        client = _build_html_client()
        constants = _get_jm_constants()
        sort_key = str(sort_by or "view").strip().lower()
        count = max(1, min(10, int(count or 3)))
        scan_limit = max(count, min(50, int(scan_limit or 18)))
        page_limit = max(1, min(5, int(page_limit or 2)))

        order_by = "mr"
        if constants is not None:
            order_by = getattr(constants, "ORDER_BY_VIEW", order_by)
            if sort_key in ("latest", "new", "最新"):
                order_by = getattr(constants, "ORDER_BY_LATEST", order_by)
            elif sort_key in ("like", "likes", "favorite", "favorites", "fav", "喜爱", "喜欢", "点赞"):
                order_by = getattr(constants, "ORDER_BY_LIKE", getattr(constants, "ORDER_BY_FAVORITE", order_by))

        time_value = time_range
        if constants is not None:
            time_map = {
                "today": getattr(constants, "TIME_TODAY", time_range),
                "day": getattr(constants, "TIME_TODAY", time_range),
                "week": getattr(constants, "TIME_WEEK", time_range),
                "month": getattr(constants, "TIME_MONTH", time_range),
                "all": getattr(constants, "TIME_ALL", time_range),
            }
            time_value = time_map.get(str(time_range or "all").lower(), time_range)

        results = []
        seen = set()
        for page in range(1, page_limit + 1):
            page_data = client.search_tag(
                tag,
                page=page,
                order_by=order_by,
                time=time_value,
                category=category,
            )
            for item in _iter_id_title_tag(page_data):
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                item["source"] = f"tag:{tag}"
                item["sort_by"] = sort_key
                results.append(item)
                if len(results) >= scan_limit:
                    break
            if len(results) >= scan_limit:
                break

        if not results:
            return []

        should_enrich = sort_key in (
            "view", "views", "click", "clicks", "观看", "点击",
            "like", "likes", "favorite", "favorites", "fav", "喜爱", "喜欢", "点赞",
        )
        if should_enrich:
            for item in results:
                try:
                    detail = client.get_album_detail(item["id"])
                    item["views"] = _parse_count_text(_pick_detail_value(detail, "views", "total_views"))
                    item["likes"] = _parse_count_text(_pick_detail_value(detail, "likes", "like_count", "favorite_count"))
                except Exception:
                    item.setdefault("views", 0)
                    item.setdefault("likes", 0)

            if sort_key in ("like", "likes", "favorite", "favorites", "fav", "喜爱", "喜欢", "点赞"):
                results.sort(key=lambda item: item.get("likes", 0), reverse=True)
            else:
                results.sort(key=lambda item: item.get("views", 0), reverse=True)

        label_map = {
            "view": "点击",
            "views": "点击",
            "click": "点击",
            "clicks": "点击",
            "观看": "点击",
            "点击": "点击",
            "like": "喜爱",
            "likes": "喜爱",
            "favorite": "喜爱",
            "favorites": "喜爱",
            "fav": "喜爱",
            "喜爱": "喜爱",
            "喜欢": "喜爱",
            "点赞": "喜爱",
        }
        for item in results:
            item["ranking"] = f"{tag}{label_map.get(sort_key, '推荐')}"

        return results[:count]
    except JmDownloadError:
        raise
    except Exception as exc:
        raise JmDownloadError(f"获取 JM 标签推荐失败: {exc}") from exc

def _call_search_site(client, query: str, page: int, order_by, time_value, category: str):
    try:
        return client.search_site(
            query,
            page=page,
            order_by=order_by,
            time=time_value,
            category=category,
        )
    except TypeError:
        try:
            return client.search_site(query, page=page)
        except TypeError:
            return client.search_site(query, page)


def _enrich_album_summary(client, item: dict) -> None:
    try:
        detail = client.get_album_detail(item["id"])
    except Exception:
        return
    item["author"] = _pick_detail_value(detail, "author", "authors", "artist", "artists") or ""
    item["views"] = _parse_count_text(_pick_detail_value(detail, "views", "total_views"))
    item["likes"] = _parse_count_text(_pick_detail_value(detail, "likes", "like_count", "favorite_count"))
    item["page_count"] = _pick_detail_value(detail, "page_count", "photo_count", "episode_count", "pages") or ""


def _score_title_match(query: str, title: str) -> int:
    query_norm = "".join(str(query or "").lower().split())
    title_norm = "".join(str(title or "").lower().split())
    if not query_norm or not title_norm:
        return 0
    if query_norm == title_norm:
        return 1000
    if query_norm in title_norm:
        return 700 + min(200, len(query_norm))
    score = 0
    for token in str(query or "").lower().split():
        if token and token in title_norm:
            score += min(80, len(token) * 8)
    return score


def fetch_title_search_results(
    query: str,
    count: int = 5,
    category: str = "all",
    page_limit: int = 2,
    enrich: bool = True,
):
    query = str(query or "").strip()
    if not query:
        raise JmDownloadError("Please provide a JM title keyword")

    try:
        client = _build_html_client()
        constants = _get_jm_constants()
        count = max(1, min(10, int(count or 5)))
        page_limit = max(1, min(5, int(page_limit or 2)))

        order_by = "mr"
        time_value = "all"
        if constants is not None:
            order_by = getattr(constants, "ORDER_BY_LATEST", getattr(constants, "ORDER_BY_VIEW", order_by))
            time_value = getattr(constants, "TIME_ALL", time_value)

        results = []
        seen = set()
        for page in range(1, page_limit + 1):
            page_data = _call_search_site(client, query, page, order_by, time_value, category)
            for item in _iter_id_title_tag(page_data):
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                item["source"] = f"title:{query}"
                item["match_score"] = _score_title_match(query, item.get("title", ""))
                results.append(item)
                if len(results) >= max(count * 3, count):
                    break
            if len(results) >= max(count * 3, count):
                break

        if enrich:
            for item in results[: max(count * 2, count)]:
                _enrich_album_summary(client, item)

        results.sort(key=lambda item: (item.get("match_score", 0), item.get("views", 0)), reverse=True)
        return results[:count]
    except JmDownloadError:
        raise
    except Exception as exc:
        raise JmDownloadError(f"JM title search failed: {exc}") from exc

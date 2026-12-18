from __future__ import annotations

import base64
import html
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from components.i18n import current_locale, tr
from data_factory.normalization import safe_url

_ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=4)
def _asset_data_uri(path: str) -> str:
    asset = Path(path)
    if not asset.is_absolute():
        asset = _ROOT / asset
    if not asset.exists():
        return ""
    mime = "image/webp" if asset.suffix.lower() == ".webp" else "image/png"
    payload = base64.b64encode(asset.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{payload}"


@lru_cache(maxsize=1)
def render_direction_icon() -> str:
    """Phosphor regular arrow, shared by navigation and planning actions."""
    svg = (_ROOT / "assets/icons/arrow-up-right.svg").read_text(encoding="utf-8")
    return svg.replace('<svg ', '<svg class="aw-icon" aria-hidden="true" focusable="false" ')


def render_hero(locale: str = "zh_CN") -> str:
    hero_uri = _asset_data_uri("assets/images/animeway-hero.webp")
    safe_uri = html.escape(hero_uri, quote=True)
    return f"""
<section class="hero-container aw-reveal" style="--hero-image: url('{safe_uri}')">
    <div class="hero-grid" aria-hidden="true"></div>
    <div class="hero-orbit hero-orbit--one" aria-hidden="true"></div>
    <div class="hero-orbit hero-orbit--two" aria-hidden="true"></div>
    <div class="hero-content">
        <div class="hero-eyebrow"><span class="signal-dot"></span>{tr("hero_eyebrow", locale=locale)}</div>
        <div class="hero-title">{tr("hero_title", locale=locale)}</div>
        <p class="hero-subtitle">{tr("hero_subtitle", locale=locale)}</p>
        <div class="hero-trilingual">
            <span>{tr("hero_en", locale=locale)}</span>
            <span>{tr("hero_jp", locale=locale)}</span>
        </div>
        <div class="hero-stats">
            <div class="hero-stat">
                <span class="hero-stat__value">{tr("hero_local_value", locale=locale)}</span>
                <span class="hero-stat__label">{tr("hero_local", locale=locale)}</span>
            </div>
            <div class="hero-stat">
                <span class="hero-stat__value">{tr("hero_points_value", locale=locale)}</span>
                <span class="hero-stat__label">{tr("hero_points", locale=locale)}</span>
            </div>
            <div class="hero-stat">
                <span class="hero-stat__value">{tr("hero_route_value", locale=locale)}</span>
                <span class="hero-stat__label">{tr("hero_route", locale=locale)}</span>
            </div>
        </div>
    </div>
    <div class="hero-coordinate" aria-hidden="true">
        <span>35.6812° N</span><span>139.7671° E</span>
    </div>
    <div class="hero-scroll" aria-hidden="true"><span></span>SCROLL TO DEPART</div>
</section>
"""


def render_app_header(locale: str = "zh_CN") -> str:
    subtitle = {"zh_CN": "次元航线", "en_US": "Anime pilgrimage", "ja_JP": "聖地巡礼"}.get(locale, "次元航线")
    skip_text = html.escape(tr("skip_to_main", locale=locale))
    home_aria = html.escape(tr("brand_home_aria", locale=locale), quote=True)
    return f"""
<a class="skip-link button-sm" href="#aw-main">{skip_text}</a>
<header class="app-masthead">
  <a class="app-brand" href="/" aria-label="{home_aria}"><span class="app-brand__symbol" aria-hidden="true">{render_direction_icon()}</span><span class="title-2">AnimeWay</span><span class="app-brand__subtitle caption-2">{subtitle}</span></a>
  <span class="app-masthead__note caption-2">Tokyo · 聖地巡礼</span>
</header>
<div id="aw-main" tabindex="-1"></div>
"""


def render_planner_hero(catalog: dict, locale: str = "zh_CN") -> str:
    copy = {
        "zh_CN": ("把喜欢的故事，", "走成自己的旅程", "从东京精选圣地出发，把作品、日期与旅行节奏，整理成一份可以随时调整的巡礼路书。", "开始规划", "本地表单无需 API Key", "部精选作品", "处巡礼地点", "日东京行程", "东京街道的动漫风格插画", "从故事出发，在街角相遇"),
        "en_US": ("Your favorite stories,", "a journey of your own", "Turn Tokyo anime locations, your dates and your pace into a pilgrimage routebook you can keep refining.", "Plan your trip", "Local forms need no API key", "selected titles", "pilgrimage places", "days in Tokyo", "Anime style illustration of a Tokyo street", "Where stories meet the streets"),
        "ja_JP": ("好きな物語から、", "自分だけの旅へ", "東京の聖地、日付、旅のペースから、いつでも調整できる巡礼プランを作りましょう。", "旅を計画する", "ローカルフォームは API キー不要", "作品を収録", "か所の聖地", "日間の東京旅", "東京の街を描いたアニメ風イラスト", "物語の先で、街に出会う"),
    }
    first, second, description, action, hint, works, places, days, alt, caption = copy.get(locale, copy["zh_CN"])
    image = html.escape(_asset_data_uri("assets/images/animeway-hero.webp"), quote=True)
    facts_aria = html.escape(tr("hero_facts_aria", locale=locale), quote=True)
    return f"""
<section class="planner-hero" aria-labelledby="planner-title">
  <div class="planner-hero__copy">
    <h1 id="planner-title" class="heading-2">{first}<br>{second}</h1>
    <p class="body-3">{description}</p>
    <div class="planner-hero__action"><a class="primary-link button-md" href="#aw-planner">{action}<span aria-hidden="true">{render_direction_icon()}</span></a><span class="caption-2">{hint}</span></div>
    <div class="hero-facts" aria-label="{facts_aria}">
      <div><strong class="title-1">{len(catalog.get("anime", [])):02d}</strong><span class="caption-2">{works}</span></div>
      <div><strong class="title-1">{len(catalog.get("locations", [])):02d}</strong><span class="caption-2">{places}</span></div>
      <div><strong class="title-1">1—3</strong><span class="caption-2">{days}</span></div>
    </div>
  </div>
  <figure class="planner-hero__visual"><img src="{image}" alt="{alt}"><figcaption class="caption-2"><span>{caption}</span><span aria-hidden="true">{render_direction_icon()}</span></figcaption></figure>
</section>
<div id="aw-planner" tabindex="-1"></div>
"""


def render_agent_intro(*, qwen_ready: bool, amap_ready: bool, locale: str = "zh_CN") -> str:
    copy = {
        "zh_CN": ("从一个想法开始", "说出作品、日期和旅行节奏，查找地点，核对路线，再保存为自己的行程。", "已连接", "未配置", "描述想法", "核对路线", "保存行程"),
        "en_US": ("Start with an idea", "Share a title, date and pace. Find places, review the route and save your trip.", "Connected", "Not configured", "Describe your trip", "Review your route", "Save your trip"),
        "ja_JP": ("ひとつの希望から", "作品、日付、ペースを伝え、場所と経路を確認して旅程を保存します。", "接続済み", "未設定", "希望を伝える", "経路を確認", "旅程を保存"),
    }
    title, description, ready, missing, one, two, three = copy.get(locale, copy["zh_CN"])
    return f"""
<section class="agent-intro">
  <h2 class="heading-5">{title}</h2><p class="body-6">{description}</p>
  <div class="agent-intro__services caption-2"><span>Qwen · {ready if qwen_ready else missing}</span><span>高德地点补充 · {ready if amap_ready else missing}</span></div>
</section>
<div class="agent-steps"><div><b>01</b><span>{one}</span></div><div><b>02</b><span>{two}</span></div><div><b>03</b><span>{three}</span></div></div>
"""


def render_empty_trips(locale: str | None = None) -> str:
    active_locale = locale or current_locale()
    return f"""
<section class="empty-state" aria-labelledby="empty-trip-title">
  <span class="empty-state__mark" aria-hidden="true">{render_direction_icon()}</span>
  <h3 id="empty-trip-title" class="heading-5">{tr("empty_trips_title", locale=active_locale)}</h3>
  <p class="body-6">{tr("empty_trips_body", locale=active_locale)}</p>
  <span class="caption-2">{tr("empty_trips_hint", locale=active_locale)}</span>
</section>
"""


def render_section_header(title: str, kicker: str, description: str) -> str:
    return f"""
<header class="section-heading aw-reveal">
    <div class="section-heading__kicker">{html.escape(kicker)}</div>
    <h2>{html.escape(title)}</h2>
    <p>{html.escape(description)}</p>
</header>
"""


def render_anime_card(spot: dict, locale: str = "zh_CN") -> str:
    """Render an escaped pilgrimage spot card."""
    raw_img = spot.get("image") or spot.get("img")
    img_src = safe_url(raw_img) or ""
    if "plan=h" in img_src:
        img_src = img_src.replace("plan=h160", "plan=h360")

    name = spot.get("spot_name") or spot.get("name") or tr("unknown_location", locale=locale)
    anime = spot.get("anime_name") or spot.get("_anime_name") or tr("unknown_anime", locale=locale)
    city = spot.get("_city") or spot.get("city") or tr("unknown_city", locale=locale)
    try:
        lat, lon = float(spot.get("lat", 0)), float(spot.get("lon", 0))
    except (TypeError, ValueError):
        lat, lon = 0.0, 0.0

    map_url = "https://www.google.com/maps/search/?" + urlencode(
        {"api": "1", "query": f"{lat},{lon}"}
    )
    description = spot.get("description") or spot.get("content") or tr(
        "spot_fallback", locale=locale, city=city
    )

    safe_name = html.escape(str(name), quote=True)
    safe_anime = html.escape(str(anime), quote=True)
    safe_city = html.escape(str(city), quote=True)
    safe_description = html.escape(str(description), quote=True)
    safe_map_url = html.escape(map_url, quote=True)
    if img_src:
        safe_img_src = html.escape(img_src, quote=True)
        preview_alt = html.escape(tr("spot_preview_alt", locale=locale, name=str(name)), quote=True)
        preview_caption = html.escape(tr("spot_preview_caption", locale=locale))
        media = (
            '<div class="spot-card__preview">'
            f'<img class="spot-card__img" src="{safe_img_src}" alt="{preview_alt}" '
            'loading="lazy" referrerpolicy="no-referrer">'
            f'<span>{preview_caption}</span></div>'
        )
    else:
        media = """
<div class="spot-card__fallback" aria-hidden="true">
    <span class="spot-card__fallback-ring"></span>
    <span>NO VISUAL<br>COORDINATE</span>
</div>
"""

    return f"""
<article class="spot-card aw-reveal">
    <div class="spot-card__media">
        {media}
        <div class="spot-card__index">WAYPOINT</div>
    </div>
    <div class="spot-card__body">
        <div class="spot-card__topline">
            <div class="spot-card__title">{safe_name}</div>
            <div class="location-badge">⌖ {safe_city}</div>
        </div>
        <div class="spot-card__tags">
            <span class="anime-tag">PLAY · {safe_anime}</span>
            <span class="anime-tag anime-tag--coord">{lat:.4f} / {lon:.4f}</span>
        </div>
        <p class="spot-card__description">{safe_description}</p>
        <a href="{safe_map_url}" target="_blank" rel="noopener noreferrer" class="nav-btn">
            <span>↗</span> {tr("navigate", locale=locale)}
        </a>
        {f'<a href="https://anitabi.cn/map?bangumiId={html.escape(str(spot.get("anime_id")), quote=True)}" target="_blank" rel="noopener noreferrer" class="spot-card__source">{html.escape(tr("anitabi_source_link", locale=locale))}</a>' if img_src and urlsplit(img_src).hostname == "image.anitabi.cn" and str(spot.get("anime_id", "")).isdigit() else ""}
    </div>
</article>
"""


def render_agent_status(stage: str, message: str) -> str:
    icons = {
        "thinking": "◌",
        "searching": "⌕",
        "done": "✓",
        "error": "△",
        "writing": "✎",
    }
    icon = icons.get(stage, "◇")
    safe_message = html.escape(str(message), quote=True)
    return f"""
<div class="agent-box aw-reveal">
    <div class="agent-box__icon">{icon}</div>
    <div>
        <div class="agent-box__label">ANIMEWAY SIGNAL</div>
        <div class="agent-box__message">{safe_message}</div>
    </div>
</div>
"""

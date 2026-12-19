import asyncio
import io
import os
from typing import Any, Optional

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from database import level_from_xp, xp_for_level

VC_MILESTONES_HOURS = [
    10, 50, 100, 300, 500, 750, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 10000
]

_AVATAR_CACHE: dict[str, bytes] = {}
_MAX_CACHE = 300


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    base = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        [
            os.path.join(base, "segoeuib.ttf"),
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            os.path.join(base, "segoeui.ttf"),
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _fmt_compact(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return f"{n:,}"


def _fmt_vc_hours(mins: int) -> str:
    if mins <= 0:
        return "0h"
    hrs = mins / 60.0
    if hrs >= 100:
        return f"{round(hrs):,}h"
    return f"{hrs:.1f}".rstrip("0").rstrip(".") + "h"


def _vc_milestone_progress(mins: int) -> tuple[float, str]:
    hrs = mins / 60.0
    prev_m = 0.0
    for m in VC_MILESTONES_HOURS:
        if hrs < m:
            ratio = (hrs - prev_m) / max(1.0, (m - prev_m))
            return max(0.0, min(1.0, ratio)), f"Next: {m:,}h"
        prev_m = float(m)
    return 1.0, "MAX TIER"


def _level_progress(xp: int, lvl: int) -> float:
    floor_xp = xp_for_level(lvl)
    next_xp = xp_for_level(lvl + 1)
    needed = max(1, next_xp - floor_xp)
    return max(0.0, min(1.0, (xp - floor_xp) / needed))


def _truncate(draw: ImageDraw.ImageDraw, text: str, font: Any, max_w: float) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    while len(text) > 1 and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


async def _fetch_one_avatar(session: aiohttp.ClientSession, url: str) -> Optional[bytes]:
    if not url:
        return None
    if url in _AVATAR_CACHE:
        return _AVATAR_CACHE[url]
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
            if resp.status == 200:
                data = await resp.read()
                if len(_AVATAR_CACHE) >= _MAX_CACHE:
                    _AVATAR_CACHE.clear()
                _AVATAR_CACHE[url] = data
                return data
    except Exception:
        return None
    return None


async def fetch_avatars(urls: list[str]) -> list[Optional[bytes]]:
    if not urls:
        return []
    async with aiohttp.ClientSession() as session:
        return await asyncio.gather(*(_fetch_one_avatar(session, u) for u in urls))


def _make_circle_mask(size: int) -> Image.Image:
    scale = 4
    big = Image.new("L", (size * scale, size * scale), 0)
    ImageDraw.Draw(big).ellipse([0, 0, size * scale - 1, size * scale - 1], fill=255)
    return big.resize((size, size), Image.Resampling.LANCZOS)


def _render_levelup_sync(
    avatar_blob: Optional[bytes],
    old_level: int,
    new_level: int,
    rank_name: Optional[str] = None,
    rank_color: Optional[tuple[int, int, int]] = None,
) -> bytes:
    width, height = 480, 144
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas, "RGBA")

    outline_col = (*rank_color, 180) if rank_color else (66, 70, 82, 255)
    draw.rounded_rectangle(
        [2, 2, width - 3, height - 3],
        radius=22,
        fill=(43, 45, 49, 255),
        outline=outline_col,
        width=2 if rank_color else 1,
    )

    av_size = 98
    av_x = 26
    av_y = (height - av_size) // 2

    if rank_color:
        ring = 4
        draw.ellipse(
            [av_x - ring, av_y - ring, av_x + av_size + ring, av_y + av_size + ring],
            fill=(*rank_color, 255),
        )

    mask = _make_circle_mask(av_size)
    if avatar_blob:
        try:
            av = Image.open(io.BytesIO(avatar_blob)).convert("RGBA")
            av = av.resize((av_size, av_size), Image.Resampling.LANCZOS)
            canvas.paste(av, (av_x, av_y), mask)
        except Exception:
            draw.ellipse([av_x, av_y, av_x + av_size, av_y + av_size], fill=(64, 68, 78, 255))
    else:
        draw.ellipse([av_x, av_y, av_x + av_size, av_y + av_size], fill=(64, 68, 78, 255))

    area_left = av_x + av_size + 18
    area_right = width - 22
    center_x = (area_left + area_right) / 2
    lvl_text = f"{old_level}  •  {new_level}"

    if rank_name:
        f_head = _load_font(40, bold=True)
        f_lvls = _load_font(28, bold=True)
        f_rank = _load_font(18, bold=True)

        head_w = draw.textlength("Level-up!", font=f_head)
        draw.text((center_x - head_w / 2, 14), "Level-up!", font=f_head, fill=(246, 247, 250))

        lvl_w = draw.textlength(lvl_text, font=f_lvls)
        draw.text((center_x - lvl_w / 2, 62), lvl_text, font=f_lvls, fill=(235, 238, 245))

        badge = _truncate(draw, rank_name.upper(), f_rank, area_right - area_left - 28)
        badge_w = draw.textlength(badge, font=f_rank)
        fill_col = rank_color if rank_color else (47, 196, 178)
        pad_x = 14
        draw.rounded_rectangle(
            [center_x - badge_w / 2 - pad_x, 102, center_x + badge_w / 2 + pad_x, 130],
            radius=8,
            fill=(*fill_col, 42),
            outline=(*fill_col, 170),
            width=1,
        )
        draw.text((center_x - badge_w / 2, 105), badge, font=f_rank, fill=fill_col)
    else:
        f_head = _load_font(48, bold=True)
        f_lvls = _load_font(36, bold=True)

        head_w = draw.textlength("Level-up!", font=f_head)
        draw.text((center_x - head_w / 2, 22), "Level-up!", font=f_head, fill=(246, 247, 250))

        lvl_w = draw.textlength(lvl_text, font=f_lvls)
        draw.text((center_x - lvl_w / 2, 82), lvl_text, font=f_lvls, fill=(235, 238, 245))

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


async def build_levelup_image(
    avatar_url: str,
    old_level: int,
    new_level: int,
    rank_name: Optional[str] = None,
    rank_color: Optional[tuple[int, int, int]] = None,
) -> bytes:
    blobs = await fetch_avatars([avatar_url])
    blob = blobs[0] if blobs else None
    return await asyncio.to_thread(
        _render_levelup_sync, blob, old_level, new_level, rank_name, rank_color
    )


def _render_sync(
    guild_name: str,
    category: str,
    category_label: str,
    page: int,
    total_pages: int,
    rows: list[dict[str, Any]],
    avatar_blobs: list[Optional[bytes]],
    top_weekly_xp: int,
) -> bytes:
    width = 820
    pad_x = 22
    header_h = 68
    card_w = width - pad_x * 2
    card_h = 72
    gap = 9
    bottom_pad = 20

    if not rows:
        height = 200
        img = Image.new("RGBA", (width, height), (17, 18, 22, 255))
        draw = ImageDraw.Draw(img)
        f_title = _load_font(28, bold=True)
        f_sub = _load_font(18, bold=False)
        draw.text((pad_x, 22), _truncate(draw, guild_name, f_title, 520), font=f_title, fill=(245, 247, 252))
        draw.text((pad_x, 102), "No activity recorded in this leaderboard yet.", font=f_sub, fill=(160, 166, 180))
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    height = header_h + len(rows) * card_h + max(0, len(rows) - 1) * gap + bottom_pad
    canvas = Image.new("RGBA", (width, height), (17, 18, 22, 255))
    draw = ImageDraw.Draw(canvas)

    f_title = _load_font(29, bold=True)
    f_badge = _load_font(15, bold=True)
    f_rank = _load_font(21, bold=True)
    f_name = _load_font(20, bold=True)
    f_sub = _load_font(14, bold=False)

    badge_text = f"{category_label}  •  Page {page}/{total_pages}"
    badge_w = int(draw.textlength(badge_text, font=f_badge)) + 28
    badge_x = width - pad_x - badge_w
    draw.rounded_rectangle(
        [badge_x, 19, width - pad_x, 51],
        radius=8,
        fill=(28, 31, 39, 255),
        outline=(55, 60, 74, 255),
        width=1,
    )
    draw.text((badge_x + 14, 26), badge_text, font=f_badge, fill=(205, 210, 222))

    title_str = _truncate(draw, guild_name, f_title, badge_x - pad_x - 16)
    draw.text((pad_x, 18), title_str, font=f_title, fill=(248, 249, 252))

    row_mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(row_mask).rounded_rectangle([0, 0, card_w - 1, card_h - 1], radius=10, fill=255)

    rank_colors = {
        1: (245, 196, 55),
        2: (176, 184, 198),
        3: (218, 128, 52),
    }

    y = header_h
    for row, blob in zip(rows, avatar_blobs):
        card = Image.new("RGBA", (card_w, card_h), (33, 36, 44, 255))
        cdraw = ImageDraw.Draw(card)

        if blob:
            try:
                av = Image.open(io.BytesIO(blob)).convert("RGBA")
                av = av.resize((card_h, card_h), Image.Resampling.LANCZOS)
                card.alpha_composite(av, (0, 0))
            except Exception:
                cdraw.rectangle([0, 0, card_h, card_h], fill=(48, 52, 64, 255))
        else:
            cdraw.rectangle([0, 0, card_h, card_h], fill=(48, 52, 64, 255))

        rank_num = row["rank"]
        username = row["username"]
        overall_lvl = row["level"]
        overall_xp = max(0, int(row.get("xp", 0) or 0))
        text_xp = max(0, int(row.get("text_xp", 0) or 0))
        txt_lvl = level_from_xp(text_xp)
        vc_mins = int(row.get("voice_minutes", 0) or 0)
        vc_str = _fmt_vc_hours(vc_mins)

        if overall_xp > 0:
            txt_pct = round((text_xp / overall_xp) * 100)
            txt_pct = max(0, min(100, txt_pct))
            vc_pct = max(0, 100 - txt_pct) if vc_mins > 0 else 0
        else:
            txt_pct = 0
            vc_pct = 0

        base_split = f"Txt Level: {txt_lvl} ({txt_pct}%)  |  VC Hours: {vc_str} ({vc_pct}%)"

        if category == "text":
            headline_stat = f"TXT LVL: {txt_lvl}"
            right_stat = f"{_fmt_compact(text_xp)} XP"
            sub_line = f"{base_split}  |  Msgs: {_fmt_compact(row['messages'])}"
            progress = _level_progress(text_xp, txt_lvl)
        elif category == "voice":
            progress, next_m = _vc_milestone_progress(vc_mins)
            headline_stat = f"VC: {vc_str}"
            right_stat = next_m
            sub_line = f"{base_split}  |  Overall Lv: {overall_lvl}"
        elif category == "weekly":
            wk_xp = row.get("weekly_xp", 0)
            wk_txt = row.get("weekly_text_xp", 0)
            wk_vc = _fmt_vc_hours(row.get("weekly_voice_minutes", 0))
            headline_stat = f"+{_fmt_compact(wk_xp)} XP"
            right_stat = "This Week"
            sub_line = f"{base_split}  |  Week: +{_fmt_compact(wk_txt)} txt, {wk_vc} VC"
            progress = max(0.05, min(1.0, wk_xp / max(1, top_weekly_xp)))
        else:
            headline_stat = f"LVL: {overall_lvl}"
            right_stat = f"{_fmt_compact(overall_xp)} XP"
            sub_line = base_split
            progress = _level_progress(overall_xp, overall_lvl)

        tx = card_h + 16
        right_edge = card_w - 18

        rank_txt = f"#{rank_num}"
        r_color = rank_colors.get(rank_num, (235, 238, 245))
        cdraw.text((tx, 9), rank_txt, font=f_rank, fill=r_color)
        cursor_x = tx + cdraw.textlength(rank_txt, font=f_rank)

        right_w = cdraw.textlength(right_stat, font=f_sub)
        cdraw.text((right_edge - right_w, 13), right_stat, font=f_sub, fill=(148, 156, 172))

        stat_suffix = f"  •  {headline_stat}"
        stat_w = cdraw.textlength(stat_suffix, font=f_name)
        dot_prefix = "  •  "
        dot_w = cdraw.textlength(dot_prefix, font=f_name)

        max_name_w = max(80.0, (right_edge - right_w - 14) - (cursor_x + dot_w + stat_w))
        safe_user = _truncate(cdraw, f"@{username}", f_name, max_name_w)

        cdraw.text((cursor_x, 10), dot_prefix, font=f_name, fill=(118, 125, 140))
        cursor_x += dot_w
        cdraw.text((cursor_x, 10), safe_user, font=f_name, fill=(242, 244, 248))
        cursor_x += cdraw.textlength(safe_user, font=f_name)
        cdraw.text((cursor_x, 10), stat_suffix, font=f_name, fill=(224, 228, 238))

        safe_sub = _truncate(cdraw, sub_line, f_sub, right_edge - tx)
        cdraw.text((tx, 37), safe_sub, font=f_sub, fill=(154, 162, 178))

        bar_y1 = 60
        bar_y2 = 65
        bar_w = right_edge - tx
        cdraw.rounded_rectangle([tx, bar_y1, right_edge, bar_y2], radius=3, fill=(64, 69, 82, 255))
        fill_w = int(bar_w * progress)
        if fill_w >= 4:
            cdraw.rounded_rectangle(
                [tx, bar_y1, tx + fill_w, bar_y2],
                radius=3,
                fill=(47, 196, 178, 255),
            )

        canvas.paste(card, (pad_x, y), row_mask)
        y += card_h + gap

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


async def build_leaderboard_image(
    guild_name: str,
    category: str,
    category_label: str,
    page: int,
    total_pages: int,
    rows: list[dict[str, Any]],
    avatar_urls: list[str],
    top_weekly_xp: int = 1,
) -> bytes:
    blobs = await fetch_avatars(avatar_urls)
    return await asyncio.to_thread(
        _render_sync,
        guild_name,
        category,
        category_label,
        page,
        total_pages,
        rows,
        blobs,
        top_weekly_xp,
    )

def _fit_font(
    draw: ImageDraw.ImageDraw, text: str, max_w: float, start_size: int, min_size: int = 12, bold: bool = True
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for size in range(start_size, min_size - 1, -1):
        font = _load_font(size, bold=bold)
        if draw.textlength(text, font=font) <= max_w:
            return font
    return _load_font(min_size, bold=bold)


def _render_rank_sync(
    avatar_blob: Optional[bytes],
    display_name: str,
    username: str,
    rank_pos: int,
    level: int,
    total_xp: int,
    txt_level: int,
    txt_xp: int,
    voice_minutes: int,
    messages: int,
    reactions: int,
    in_level_xp: int,
    needed_xp: int,
    rank_name: Optional[str] = None,
    rank_color: Optional[tuple[int, int, int]] = None,
) -> bytes:
    width, height = 840, 246
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas, "RGBA")

    accent = rank_color if rank_color else (47, 196, 178)

    # Outer dark rounded card
    draw.rounded_rectangle(
        [2, 2, width - 3, height - 3],
        radius=20,
        fill=(33, 36, 44, 255),
        outline=(*accent, 170),
        width=2,
    )

    # Left circular avatar with rank-colored ring
    av_size = 148
    av_x = 28
    av_y = (height - av_size) // 2
    ring = 4
    draw.ellipse(
        [av_x - ring, av_y - ring, av_x + av_size + ring, av_y + av_size + ring],
        fill=(*accent, 255),
    )

    mask = _make_circle_mask(av_size)
    if avatar_blob:
        try:
            av = Image.open(io.BytesIO(avatar_blob)).convert("RGBA")
            av = av.resize((av_size, av_size), Image.Resampling.LANCZOS)
            canvas.paste(av, (av_x, av_y), mask)
        except Exception:
            draw.ellipse([av_x, av_y, av_x + av_size, av_y + av_size], fill=(56, 60, 72, 255))
    else:
        draw.ellipse([av_x, av_y, av_x + av_size, av_y + av_size], fill=(56, 60, 72, 255))

    tx = av_x + av_size + 26
    right_edge = width - 26
    content_w = right_edge - tx

    f_name = _load_font(27, bold=True)
    f_stat_big = _load_font(24, bold=True)
    f_stat_lbl = _load_font(12, bold=True)
    f_sub = _load_font(15, bold=False)
    f_badge = _load_font(13, bold=True)

    # Top-right: RANK #X  |  LVL X
    rank_colors = {
        1: (245, 196, 55),
        2: (176, 184, 198),
        3: (218, 128, 52),
    }
    rank_val = f"#{rank_pos}"
    lvl_val = str(level)

    lvl_val_w = draw.textlength(lvl_val, font=f_stat_big)
    lvl_lbl_w = draw.textlength("LEVEL", font=f_stat_lbl)
    lvl_block_w = max(lvl_val_w, lvl_lbl_w)

    rank_val_w = draw.textlength(rank_val, font=f_stat_big)
    rank_lbl_w = draw.textlength("RANK", font=f_stat_lbl)
    rank_block_w = max(rank_val_w, rank_lbl_w)

    lvl_right = right_edge
    rank_right = lvl_right - lvl_block_w - 22

    draw.text((lvl_right - lvl_lbl_w, 20), "LEVEL", font=f_stat_lbl, fill=(142, 150, 166))
    draw.text((lvl_right - lvl_val_w, 34), lvl_val, font=f_stat_big, fill=accent)

    draw.text((rank_right - rank_lbl_w, 20), "RANK", font=f_stat_lbl, fill=(142, 150, 166))
    draw.text(
        (rank_right - rank_val_w, 34),
        rank_val,
        font=f_stat_big,
        fill=rank_colors.get(rank_pos, (242, 244, 248)),
    )

    # Top-left: Display name
    max_name_w = (rank_right - rank_block_w - 18) - tx
    safe_name = _truncate(draw, display_name, f_name, max(120.0, max_name_w))
    draw.text((tx, 22), safe_name, font=f_name, fill=(246, 247, 250))

    # Second line: Valorant rank pill + @username • total XP
    cur_x = float(tx)
    if rank_name:
        badge_txt = rank_name.upper()
        bw = draw.textlength(badge_txt, font=f_badge)
        draw.rounded_rectangle(
            [cur_x, 58, cur_x + bw + 18, 80],
            radius=6,
            fill=(*accent, 42),
            outline=(*accent, 175),
            width=1,
        )
        draw.text((cur_x + 9, 61), badge_txt, font=f_badge, fill=accent)
        cur_x += bw + 28

    meta_str = f"@{username}  •  {total_xp:,} Total XP"
    safe_meta = _truncate(draw, meta_str, f_sub, max(80.0, (rank_right - rank_block_w - 14) - cur_x))
    draw.text((cur_x, 60), safe_meta, font=f_sub, fill=(154, 162, 178))

    # Middle row: 4 stat tiles
    hrs, mins = divmod(voice_minutes, 60)
    voice_str = f"{hrs:,}h {mins}m" if hrs else f"{mins}m"
    vc_xp = max(0, total_xp - txt_xp)

    tiles = [
        ("TXT LEVEL", str(txt_level), f"{_fmt_compact(txt_xp)} XP"),
        ("VOICE TIME", voice_str, f"{_fmt_compact(vc_xp)} XP"),
        ("MESSAGES", f"{messages:,}", "Sent"),
        ("REACTIONS", f"{reactions:,}", "Given"),
    ]

    gap = 10
    tile_w = (content_w - gap * 3) / 4
    tile_y1, tile_y2 = 96, 164
    f_tile_lbl = _load_font(11, bold=True)
    f_tile_sub = _load_font(12, bold=False)

    for i, (label, val, sub) in enumerate(tiles):
        x1 = int(tx + i * (tile_w + gap))
        x2 = int(x1 + tile_w)
        draw.rounded_rectangle(
            [x1, tile_y1, x2, tile_y2],
            radius=10,
            fill=(23, 25, 31, 255),
            outline=(52, 56, 68, 255),
            width=1,
        )
        draw.text((x1 + 12, tile_y1 + 9), label, font=f_tile_lbl, fill=(138, 146, 162))
        f_val = _fit_font(draw, val, (x2 - x1) - 24, start_size=19, min_size=13, bold=True)
        draw.text((x1 + 12, tile_y1 + 25), val, font=f_val, fill=(244, 246, 250))
        draw.text((x1 + 12, tile_y1 + 48), sub, font=f_tile_sub, fill=(142, 150, 166))

    # Bottom row: Progress bar to next level
    progress = max(0.0, min(1.0, in_level_xp / max(1, needed_xp)))
    pct = min(100, round(progress * 100))

    f_prog = _load_font(14, bold=True)
    prog_left = f"Progress to Level {level + 1}"
    prog_right = f"{in_level_xp:,} / {needed_xp:,} XP  ({pct}%)"
    pr_w = draw.textlength(prog_right, font=f_prog)

    draw.text((tx, 179), prog_left, font=f_prog, fill=(208, 214, 226))
    draw.text((right_edge - pr_w, 179), prog_right, font=f_prog, fill=(168, 176, 192))

    bar_y1, bar_y2 = 204, 222
    bar_w = right_edge - tx
    draw.rounded_rectangle([tx, bar_y1, right_edge, bar_y2], radius=9, fill=(52, 56, 68, 255))
    fill_w = int(bar_w * progress)
    if fill_w > 0:
        fill_w = max(16, fill_w)
        draw.rounded_rectangle(
            [tx, bar_y1, min(right_edge, tx + fill_w), bar_y2],
            radius=9,
            fill=(47, 196, 178, 255),
        )

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


async def build_rank_card(
    avatar_url: str,
    display_name: str,
    username: str,
    rank_pos: int,
    level: int,
    total_xp: int,
    txt_level: int,
    txt_xp: int,
    voice_minutes: int,
    messages: int,
    reactions: int,
    in_level_xp: int,
    needed_xp: int,
    rank_name: Optional[str] = None,
    rank_color: Optional[tuple[int, int, int]] = None,
) -> bytes:
    blobs = await fetch_avatars([avatar_url])
    blob = blobs[0] if blobs else None
    return await asyncio.to_thread(
        _render_rank_sync,
        blob,
        display_name,
        username,
        rank_pos,
        level,
        total_xp,
        txt_level,
        txt_xp,
        voice_minutes,
        messages,
        reactions,
        in_level_xp,
        needed_xp,
        rank_name,
        rank_color,
    )
    
def _build_wrapped_sync(
    avatar_bytes: Optional[bytes],
    username: str,
    rank_pos: int,
    total_members: int,
    level: int,
    total_xp: int,
    txt_pct: int,
    vc_pct: int,
    voice_minutes: int,
    archetype: str,
    rank_name: Optional[str],
    rank_color: tuple[int, int, int],
    stats: dict,
) -> bytes:
    W, H = 720, 1020
    img = Image.new("RGBA", (W, H), (19, 21, 26, 255))
    draw = ImageDraw.Draw(img)

    # Outer accent border + header glow
    draw.rounded_rectangle((12, 12, W - 12, H - 12), radius=24, outline=(*rank_color, 90), width=3)
    draw.rounded_rectangle((32, 32, W - 32, 230), radius=20, fill=(28, 31, 38, 255))

    f_title = _load_font(22, bold=True)
    f_name = _load_font(34, bold=True)
    f_sub = _load_font(18, bold=False)
    f_stat_lbl = _load_font(14, bold=False)
    f_stat_val = _load_font(22, bold=True)
    f_small = _load_font(15, bold=False)

    draw.text((56, 50), "TWON SERVER  •  2026 WRAPPED", fill=rank_color, font=f_title)

    # Circular avatar
    av_size = 112
    av_x, av_y = 56, 92
    if avatar_bytes:
        try:
            av = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA").resize((av_size, av_size))
        except Exception:
            av = Image.new("RGBA", (av_size, av_size), (60, 65, 75, 255))
    else:
        av = Image.new("RGBA", (av_size, av_size), (60, 65, 75, 255))
    mask = Image.new("L", (av_size, av_size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, av_size, av_size), fill=255)
    img.paste(av, (av_x, av_y), mask)
    draw.ellipse((av_x - 3, av_y - 3, av_x + av_size + 3, av_y + av_size + 3), outline=rank_color, width=3)

    pct_top = (rank_pos / max(1, total_members)) * 100
    draw.text((192, 98), f"@{username}", fill=(255, 255, 255), font=f_name)
    tier_txt = f"Level {level}  •  {rank_name}" if rank_name else f"Level {level}"
    draw.text((192, 144), f"#{rank_pos} of {total_members} (Top {pct_top:.1f}%)  •  {tier_txt}", fill=(195, 200, 210), font=f_sub)
    draw.text((192, 174), f"Archetype: {archetype}", fill=rank_color, font=f_sub)

    # Text vs VC split bar
    draw.text((40, 252), f"TEXT {txt_pct}%", fill=(160, 205, 255), font=f_small)
    draw.text((W - 120, 252), f"VC {vc_pct}%", fill=(47, 196, 178), font=f_small)
    bar_x, bar_y, bar_w, bar_h = 40, 276, W - 80, 18
    draw.rounded_rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), radius=9, fill=(47, 196, 178, 255))
    txt_w = int(bar_w * (max(0, min(100, txt_pct)) / 100))
    if txt_w > 0:
        draw.rounded_rectangle((bar_x, bar_y, bar_x + max(18, txt_w), bar_y + bar_h), radius=9, fill=(108, 166, 255, 255))

    # 2-column stat card grid
    vc_hours = voice_minutes / 60.0
    vc_days = vc_hours / 24.0
    cards = [
        ("TOTAL XP", f"{_fmt_compact(total_xp)} XP", f"{stats.get('xp_per_msg', 0):.1f} avg XP/msg"),
        ("VC TIME", f"{vc_hours:,.0f}h", f"~{vc_days:,.1f} full days"),
        ("2026 MESSAGES", f"{stats.get('msg_count_2026', 0):,}", f"{stats.get('images_sent', 0):,} images/GIFs"),
        ("TOP CHANNEL", stats.get("top_channel", "N/A"), f"{stats.get('top_channel_pct', 0)}% of msgs"),
        ("PEAK HOUR", stats.get("peak_hour_label", "N/A"), stats.get("chronotype", "")),
        ("BUSIEST DAY", stats.get("busiest_day", "N/A"), f"{stats.get('busiest_day_count', 0):,} msgs"),
        ("LONGEST STREAK", f"{stats.get('longest_streak', 0)} days", "consecutive active"),
        ("SERVER BESTIE", stats.get("top_reply_name", "None yet"), f"{stats.get('top_reply_count', 0)} replies"),
        ("SIGNATURE WORD", stats.get("top_word", "N/A"), f"used {stats.get('top_word_count', 0):,}x"),
        ("TOP EMOJI", stats.get("top_emoji", "N/A"), f"used {stats.get('top_emoji_count', 0):,}x"),
    ]

    col_w = 308
    row_h = 112
    gap_x, gap_y = 24, 18
    start_x, start_y = 40, 322

    for i, (label, val, sub) in enumerate(cards):
        col = i % 2
        row = i // 2
        x = start_x + col * (col_w + gap_x)
        y = start_y + row * (row_h + gap_y)
        draw.rounded_rectangle((x, y, x + col_w, y + row_h), radius=14, fill=(28, 31, 38, 255))
        draw.text((x + 18, y + 14), label, fill=(145, 152, 165), font=f_stat_lbl)
        draw.text((x + 18, y + 38), str(val)[:20], fill=(255, 255, 255), font=f_stat_val)
        if sub:
            draw.text((x + 18, y + 74), str(sub)[:30], fill=rank_color, font=f_small)

    # Footer
    smashes = stats.get("smashes_caught", 0)
    footer = f"Keyboard Smashes Caught: {smashes}  •  twon server"
    draw.text((40, H - 52), footer, fill=(130, 136, 148), font=f_small)

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


async def build_wrapped_card(
    avatar_url: str,
    username: str,
    rank_pos: int,
    total_members: int,
    level: int,
    total_xp: int,
    txt_pct: int,
    vc_pct: int,
    voice_minutes: int,
    archetype: str,
    rank_name: Optional[str],
    rank_color: tuple[int, int, int],
    stats: dict,
) -> bytes:
    blobs = await fetch_avatars([avatar_url])
    av_bytes = blobs[0] if blobs else None
    return await asyncio.to_thread(
        _build_wrapped_sync,
        av_bytes,
        username,
        rank_pos,
        total_members,
        level,
        total_xp,
        txt_pct,
        vc_pct,
        voice_minutes,
        archetype,
        rank_name,
        rank_color,
        stats,
    )

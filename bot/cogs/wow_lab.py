import asyncio
import copy
import io
import os
import time
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands

from core import config as bot_config
from core.db import safe_select
from core.permissions import is_officer
from core.storage import load_json, save_json

# ==============================================================================
# TNC LAB — KHU VỰC THỬ NGHIỆM 3 KÊNH "WOW PREVIEW" (CHẠY TRÊN TNC-CHATBOT)
# - Giữ nguyên 100% Bot_Albion_TNC & chức năng Siphoned Points cũ.
# - Chỉ đọc (SELECT read-only) từ user_economy, sp_metadata, member_registry.
# - Toàn bộ trạng thái sandbox lưu cô lập tại json_storage['tnc_wow_lab_v1.json'].
# ==============================================================================
WOW_LAB_STORAGE_FILE = os.path.join(bot_config.STORAGE_DIR, "tnc_wow_lab_v1.json")

DEFAULT_WAR_ROOM_SLOTS = [
    {"slotId": "p1-tank-1", "party": 1, "role": "TANK", "label": "Main Tank", "weaponId": "T8_2H_MACE_MORGANA@1", "weaponName": "Camlann Mace"},
    {"slotId": "p1-tank-2", "party": 1, "role": "TANK", "label": "Off-Tank / Engage", "weaponId": "T8_2H_HAMMER_AVALON@1", "weaponName": "Hand of Justice"},
    {"slotId": "p1-heal-1", "party": 1, "role": "HEAL", "label": "Main Healer", "weaponId": "T8_2H_HOLYSTAFF_HELL@1", "weaponName": "Fallen Staff"},
    {"slotId": "p1-heal-2", "party": 1, "role": "HEAL", "label": "Nature / Blight", "weaponId": "T8_2H_NATURESTAFF_KEEPER@1", "weaponName": "Rampant Staff"},
    {"slotId": "p1-sup-1", "party": 1, "role": "SUPPORT", "label": "Defensive Locus", "weaponId": "T8_2H_ENIGMATICORB_MORGANA@1", "weaponName": "Malevolent Locus"},
    {"slotId": "p2-sup-1", "party": 2, "role": "SUPPORT", "label": "Enigmatic / Oath", "weaponId": "T8_2H_ARCANESTAFF@1", "weaponName": "Enigmatic Staff"},
    {"slotId": "p2-dps-1", "party": 2, "role": "DPS", "label": "Clap Melee", "weaponId": "T8_2H_AXE_AVALON@1", "weaponName": "Realmbreaker"},
    {"slotId": "p2-dps-2", "party": 2, "role": "DPS", "label": "Pierce / Shred", "weaponId": "T8_2H_CLEAVER_HELL@1", "weaponName": "Carving Sword"},
    {"slotId": "p2-dps-3", "party": 2, "role": "DPS", "label": "Frost Clap", "weaponId": "T8_2H_ICEGAUNTLETS_HELL@1", "weaponName": "Permafrost Prism"},
    {"slotId": "p2-dps-4", "party": 2, "role": "DPS", "label": "Pierce / Ranged", "weaponId": "T8_MAIN_CURSEDSTAFF_AVALON@1", "weaponName": "Shadowcaller"},
]

ROLE_EMOJI = {
    "TANK": "🛡️",
    "HEAL": "🌿",
    "SUPPORT": "✨",
    "DPS": "⚔️",
}

LINKED_ROLE_METADATA_SCHEMA = [
    {
        "type": 7,  # BOOLEAN_EQUAL
        "key": "verified_tnc",
        "name": "Verified TNC",
        "description": "Đã xác thực IGN Albion trong Guild TNC",
    },
    {
        "type": 2,  # INTEGER_GREATER_THAN_OR_EQUAL
        "key": "siphoned_points",
        "name": "Siphoned Points",
        "description": "Điểm Siphoned Points tích lũy tại TNC",
    },
    {
        "type": 2,  # INTEGER_GREATER_THAN_OR_EQUAL
        "key": "pvp_fame_m",
        "name": "PvP Fame (M)",
        "description": "Tổng PvP Kill Fame (đơn vị Triệu)",
    },
    {
        "type": 7,  # BOOLEAN_EQUAL
        "key": "is_core_ready",
        "name": "Core Ready",
        "description": "Thành viên đạt chuẩn Core TNC",
    },
]

OFFICER_ROLE_NAMES = {"officer", "guild master", "admin", "phó hội", "chủ hội"}


def create_default_lab_state() -> dict:
    return {
        "category_id": None,
        "channels": {
            "components_v2": None,
            "activity_app": None,
            "linked_roles": None,
        },
        "war_room": {
            "title": "TNC CTA Preview • 10-Man Core Comp",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "slots": [
                {
                    **tpl,
                    "assigneeId": None,
                    "assigneeName": None,
                    "assigneeAvatar": None,
                    "claimedAt": None,
                }
                for tpl in DEFAULT_WAR_ROOM_SLOTS
            ],
        },
        "objectives": [],
    }


def normalize_lab_state(raw) -> dict:
    base = create_default_lab_state()
    if not isinstance(raw, dict):
        return base

    base["category_id"] = str(raw["category_id"]) if raw.get("category_id") else None
    raw_channels = raw.get("channels")
    if isinstance(raw_channels, dict):
        for key in ("components_v2", "activity_app", "linked_roles"):
            val = raw_channels.get(key)
            base["channels"][key] = str(val) if val else None

    raw_wr = raw.get("war_room")
    if isinstance(raw_wr, dict):
        title = str(raw_wr.get("title") or "").strip()
        if title:
            base["war_room"]["title"] = title
        if raw_wr.get("updated_at"):
            base["war_room"]["updated_at"] = str(raw_wr["updated_at"])
        saved_slots = raw_wr.get("slots")
        by_id = {}
        if isinstance(saved_slots, list):
            for s in saved_slots:
                if isinstance(s, dict) and s.get("slotId"):
                    by_id[str(s["slotId"])] = s
        merged_slots = []
        for tpl in DEFAULT_WAR_ROOM_SLOTS:
            saved = by_id.get(tpl["slotId"], {})
            merged_slots.append({
                **tpl,
                "assigneeId": str(saved["assigneeId"]) if saved.get("assigneeId") else None,
                "assigneeName": str(saved["assigneeName"]) if saved.get("assigneeName") else None,
                "assigneeAvatar": str(saved["assigneeAvatar"]) if saved.get("assigneeAvatar") else None,
                "claimedAt": str(saved["claimedAt"]) if saved.get("claimedAt") else None,
            })
        base["war_room"]["slots"] = merged_slots

    raw_objs = raw.get("objectives")
    if isinstance(raw_objs, list):
        now_ts = int(time.time())
        base["objectives"] = [
            o for o in raw_objs
            if isinstance(o, dict) and int(o.get("opens_at_ts") or 0) > now_ts - 600
        ][:6]

    return base


def apply_war_room_mutation(
    state: dict,
    *,
    action: str,
    actor_id: str,
    actor_name: str,
    actor_avatar: str | None,
    is_actor_officer: bool,
    slot_id: str = "",
) -> tuple[dict, str | None]:
    """Áp dụng thay đổi slot cô lập trong state. Trả về (state_mới, thông_báo_lỗi_hoặc_None)."""
    updated = copy.deepcopy(normalize_lab_state(state))
    slots = updated["war_room"]["slots"]
    now_iso = datetime.now(timezone.utc).isoformat()

    if action == "reset":
        if not is_actor_officer:
            return updated, "Chỉ Officer/Admin mới được reset bảng War Room Sandbox."
        for s in slots:
            s["assigneeId"] = None
            s["assigneeName"] = None
            s["assigneeAvatar"] = None
            s["claimedAt"] = None
        updated["war_room"]["updated_at"] = now_iso
        return updated, None

    if action == "leave":
        changed = False
        for s in slots:
            if s["assigneeId"] == actor_id or (is_actor_officer and slot_id and s["slotId"] == slot_id):
                s["assigneeId"] = None
                s["assigneeName"] = None
                s["assigneeAvatar"] = None
                s["claimedAt"] = None
                changed = True
        if not changed:
            return updated, "Bạn hiện chưa đăng ký slot nào trong bảng mẫu."
        updated["war_room"]["updated_at"] = now_iso
        return updated, None

    if action == "claim":
        target = next((s for s in slots if s["slotId"] == slot_id), None)
        if not target:
            return updated, "Slot không tồn tại."
        if target["assigneeId"] and target["assigneeId"] != actor_id and not is_actor_officer:
            return updated, f"Slot **{target['label']}** đã được **{target['assigneeName']}** đăng ký."

        for s in slots:
            if s["slotId"] == slot_id:
                s["assigneeId"] = actor_id
                s["assigneeName"] = actor_name
                s["assigneeAvatar"] = actor_avatar
                s["claimedAt"] = now_iso
            elif s["assigneeId"] == actor_id:
                s["assigneeId"] = None
                s["assigneeName"] = None
                s["assigneeAvatar"] = None
                s["claimedAt"] = None

        updated["war_room"]["updated_at"] = now_iso
        return updated, None

    return updated, "Hành động không hợp lệ."


def _get_dashboard_url() -> str:
    url = (os.getenv("DASHBOARD_URL") or bot_config.DASHBOARD_URL or "").strip().rstrip("/")
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return ""


def _get_webhook_secret() -> str:
    return (os.getenv("WEBHOOK_SECRET") or bot_config.WEBHOOK_SECRET or "").strip()


def _next_asia_maintenance_ts(now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    maint = current.replace(hour=23, minute=0, second=0, microsecond=0)
    if current >= maint:
        maint += timedelta(days=1)
    return int(maint.timestamp())


async def load_lab_state() -> dict:
    raw = await asyncio.to_thread(load_json, WOW_LAB_STORAGE_FILE, create_default_lab_state)
    return normalize_lab_state(raw)


async def save_lab_state(state: dict) -> bool:
    return await asyncio.to_thread(save_json, normalize_lab_state(state), WOW_LAB_STORAGE_FILE)


async def read_siphoned_snapshot_readonly() -> dict:
    """Đọc READ-ONLY từ user_economy và sp_metadata hiện có — không chỉnh sửa dữ liệu SP."""
    last_update = "Chưa có dữ liệu"
    rows: list[dict] = []

    meta_data, meta_err = await asyncio.to_thread(
        safe_select,
        "sp_metadata",
        columns="last_update",
        filters={"id": 1},
        single=True,
    )
    if not meta_err and isinstance(meta_data, dict):
        last_update = meta_data.get("last_update") or last_update

    econ_data, econ_err = await asyncio.to_thread(
        safe_select,
        "user_economy",
        columns="user_id, silver_pieces",
    )
    if not econ_err and isinstance(econ_data, list):
        rows = [
            {
                "user_id": str(r.get("user_id") or ""),
                "silver_pieces": int(r.get("silver_pieces") or 0),
            }
            for r in econ_data
            if isinstance(r, dict)
        ]

    rows.sort(key=lambda r: (-r["silver_pieces"], r["user_id"]))
    total_points = sum(max(0, r["silver_pieces"]) for r in rows)
    return {
        "last_update": last_update,
        "total_members": len(rows),
        "total_points": total_points,
        "rows": rows,
    }


async def read_member_profile_readonly(discord_id: str) -> dict | None:
    """Đọc READ-ONLY hồ sơ IGN từ bảng member_registry."""
    data, err = await asyncio.to_thread(
        safe_select,
        "member_registry",
        columns="discord_id, player_id, ign, region",
        filters={"discord_id": str(discord_id)},
        single=True,
    )
    if err or not isinstance(data, dict):
        return None
    return data


async def fetch_og_card_png(mode: str) -> bytes | None:
    """Gọi /api/og/tnc-card của web_dashboard để render ảnh Infographic PNG (graceful fallback)."""
    dashboard_url = _get_dashboard_url()
    secret = _get_webhook_secret()
    if not dashboard_url or not secret:
        return None

    url = f"{dashboard_url}/api/og/tnc-card?mode={mode}"
    headers = {"Authorization": f"Bearer {secret}"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200 and resp.content_type == "image/png":
                    data = await resp.read()
                    return data if data else None
    except Exception as exc:
        print(f"[wow_lab] Không thể tải OG card ({mode}): {exc}")
    return None


# ==============================================================================
# COMPONENTS V2 BUILDERS (discord.py 2.7.1 ui.LayoutView)
# ==============================================================================
def build_sp_leaderboard_view(snapshot: dict, *, has_image: bool) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    top5 = snapshot.get("rows", [])[:5]
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]

    if top5:
        lines = [
            f"{medals[i]} **{row['user_id']}** — `{row['silver_pieces']:,} SP`"
            for i, row in enumerate(top5)
        ]
        board_text = "\n".join(lines)
    else:
        board_text = "_Chưa có dữ liệu Siphoned Points trong cơ sở dữ liệu._"

    children: list[ui.Item] = [
        ui.Section(
            ui.TextDisplay(
                "## 💎 TNC SIPHONED HALL OF FAME `(Components V2)`\n"
                f"Đọc trực tiếp **Read-Only** từ dữ liệu SP thật • "
                f"**{snapshot.get('total_members', 0)}** thành viên • "
                f"Tổng **`{snapshot.get('total_points', 0):,} SP`**"
            ),
            accessory=ui.Button(
                label="Xem thẻ của tôi",
                emoji="🪪",
                style=discord.ButtonStyle.primary,
                custom_id="tnclab:sp_me",
            ),
        ),
        ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
    ]

    if has_image:
        gallery = ui.MediaGallery()
        gallery.add_item(
            media="attachment://tnc_sp_board.png",
            description="Bảng xếp hạng Top 5 Siphoned Points TNC",
        )
        children.append(gallery)
    else:
        children.append(ui.TextDisplay(board_text))

    children.append(
        ui.TextDisplay(
            f"-# 🔄 Đồng bộ SP lần cuối: `{snapshot.get('last_update', 'Chưa có dữ liệu')}` • "
            "Không đụng logic `/spupdate` của bot chính"
        )
    )
    children.append(
        ui.ActionRow(
            ui.Button(
                label="Làm mới bảng",
                emoji="🔄",
                style=discord.ButtonStyle.secondary,
                custom_id="tnclab:sp_refresh",
            )
        )
    )

    view.add_item(ui.Container(*children, accent_colour=discord.Colour(0xFBBF77)))
    return view


def build_personal_profile_view(
    member_name: str,
    profile: dict | None,
    *,
    sp_points: int,
    sp_rank: int | None,
) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    ign_line = (
        f"**`{profile['ign']}`** ({profile.get('region', 'Asia')})"
        if profile
        else "_Chưa đăng ký (`/registertnc`)_"
    )
    rank_line = f"**#{sp_rank}**" if sp_rank else "_Chưa xếp hạng_"
    container = ui.Container(
        ui.TextDisplay(
            f"### 🪪 Hộ Chiếu Chiến Binh TNC — {member_name}\n"
            f"• **IGN Albion:** {ign_line}\n"
            f"• **Siphoned Points:** **`{sp_points:,} SP`** ({rank_line})\n"
            f"• **Trạng thái dữ liệu:** Read-Only từ `member_registry` & `user_economy`"
        ),
        accent_colour=discord.Colour(0x67E8F9),
    )
    view.add_item(container)
    return view


def build_war_room_view(state: dict, *, has_image: bool) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    wr = state["war_room"]
    slots = wr["slots"]
    filled = sum(1 for s in slots if s.get("assigneeId"))

    p1_lines = []
    p2_lines = []
    options = []
    for s in slots:
        emoji = ROLE_EMOJI.get(s["role"], "⚔️")
        who = f"**{s['assigneeName']}**" if s.get("assigneeName") else "_Trống_"
        line = f"{emoji} `{s['label']}` ({s['weaponName']}) → {who}"
        if s["party"] == 1:
            p1_lines.append(line)
        else:
            p2_lines.append(line)
        options.append(
            discord.SelectOption(
                label=f"[P{s['party']}] {s['label']}",
                value=s["slotId"],
                description=f"{s['weaponName']} • {s['assigneeName'] or 'Còn trống'}"[:100],
                emoji=emoji,
            )
        )

    children: list[ui.Item] = [
        ui.Section(
            ui.TextDisplay(
                f"## ⚔️ {wr['title']}\n"
                f"Trạng thái đội hình mẫu: **`{filled}/{len(slots)}`** • "
                "Đồng bộ 2 chiều với Mini-App `/activity` (cô lập, không đụng `/massing` thật)"
            ),
            accessory=ui.Button(
                label="Rời slot",
                emoji="🚪",
                style=discord.ButtonStyle.secondary,
                custom_id="tnclab:wr_leave",
            ),
        ),
        ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
    ]

    if has_image:
        gallery = ui.MediaGallery()
        gallery.add_item(
            media="attachment://tnc_comp_sheet.png",
            description="Tactical Comp Sheet TNC Lab",
        )
        children.append(gallery)
    else:
        children.append(
            ui.TextDisplay(
                "**PARTY 1 — FRONTLINE & SUSTAIN**\n"
                + "\n".join(p1_lines)
                + "\n\n**PARTY 2 — CLAP & PIERCE**\n"
                + "\n".join(p2_lines)
            )
        )

    children.append(
        ui.ActionRow(
            ui.Select(
                custom_id="tnclab:wr_select",
                placeholder="🎯 Chọn 1 slot để đăng ký nhanh vào đội hình mẫu...",
                min_values=1,
                max_values=1,
                options=options,
            )
        )
    )
    children.append(
        ui.ActionRow(
            ui.Button(
                label="Làm mới Comp",
                emoji="🔄",
                style=discord.ButtonStyle.secondary,
                custom_id="tnclab:wr_refresh",
            ),
            ui.Button(
                label="Reset Test (Officer)",
                emoji="🧹",
                style=discord.ButtonStyle.danger,
                custom_id="tnclab:wr_reset",
            ),
        )
    )

    view.add_item(ui.Container(*children, accent_colour=discord.Colour(0x8B9CFF)))
    return view


def build_utc_objective_view(state: dict) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    now = datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    maint_ts = _next_asia_maintenance_ts(now)
    objectives = state.get("objectives", [])

    if objectives:
        obj_lines = []
        for obj in objectives[:5]:
            ts = int(obj.get("opens_at_ts") or now_ts)
            status = "🔓 **ĐÃ MỞ**" if ts <= now_ts else f"⏳ Mở <t:{ts}:R>"
            obj_lines.append(
                f"• **{obj.get('label', 'Objective')}** — {status} _(báo bởi {obj.get('reported_by', 'Officer')})_"
            )
        obj_text = "\n".join(obj_lines)
    else:
        obj_text = "_Chưa có Objective mẫu nào — bấm 1 trong 3 nút bên dưới để test đếm ngược realtime!_"

    container = ui.Container(
        ui.TextDisplay(
            "## 🕒 LIVE UTC & OBJECTIVE HUB `(Components V2)`\n"
            f"• **Giờ UTC hiện tại:** `{now.strftime('%H:%M UTC • %d/%m/%Y')}` (<t:{now_ts}:T> giờ máy bạn)\n"
            f"• **Bảo trì Albion Asia (23:00 UTC):** <t:{maint_ts}:R> _(tự đếm giây, 0 API call)_"
        ),
        ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ui.TextDisplay(f"**🎯 Radar Objective Thử Nghiệm:**\n{obj_text}"),
        ui.ActionRow(
            ui.Button(label="Node 8.4 (+15p)", emoji="💎", style=discord.ButtonStyle.primary, custom_id="tnclab:obj_node"),
            ui.Button(label="Large Chest (+25p)", emoji="📦", style=discord.ButtonStyle.success, custom_id="tnclab:obj_chest"),
            ui.Button(label="Vortex Gold (+35p)", emoji="🌀", style=discord.ButtonStyle.secondary, custom_id="tnclab:obj_vortex"),
        ),
        accent_colour=discord.Colour(0x67E8F9),
    )
    view.add_item(container)
    return view


def build_activity_launch_view() -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    dashboard_url = _get_dashboard_url()

    row_items: list[ui.Item] = [
        ui.Button(
            label="Mở TNC Mini-App (Live)",
            emoji="🚀",
            style=discord.ButtonStyle.primary,
            custom_id="tnclab:launch_activity",
        )
    ]
    if dashboard_url:
        row_items.append(
            ui.Button(
                label="Mở bản Web Preview",
                emoji="🌐",
                style=discord.ButtonStyle.link,
                url=f"{dashboard_url}/activity",
            )
        )

    container = ui.Container(
        ui.TextDisplay(
            "## 🚀 TNC COMMAND DECK — DISCORD ACTIVITY PREVIEW\n"
            "Bấm nút **Mở TNC Mini-App (Live)** để chạy trực tiếp ứng dụng chiến thuật TNC **NGAY BÊN TRONG DISCORD** "
            "(hỗ trợ cả **PC, iOS và Android**, không thoát app, không nhập mật khẩu).\n\n"
            "• **Tab 1 — War Room Sandbox:** Chọn slot Tank/Heal/Support/DPS có icon vũ khí Albion thật, đồng bộ realtime giữa nhiều người.\n"
            "• **Tab 2 — Live SP Hub:** Xem đồng hồ UTC, Hồ sơ IGN & Top 20 Siphoned Points (Read-Only từ DB thật)."
        ),
        ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ui.ActionRow(*row_items),
        ui.TextDisplay(
            "-# ⚙️ Yêu cầu đã bật **Activities (Web/iOS/Android)** + **URL Mapping `/`** trong Discord Developer Portal của bot TNC-Chatbot."
        ),
        accent_colour=discord.Colour(0x8B9CFF),
    )
    view.add_item(container)
    return view


def build_linked_roles_view() -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    dashboard_url = _get_dashboard_url()

    action_buttons: list[ui.Item] = []
    if dashboard_url:
        action_buttons.append(
            ui.Button(
                label="Kết nối & Đồng bộ Huy Hiệu TNC",
                emoji="🛡️",
                style=discord.ButtonStyle.link,
                url=f"{dashboard_url}/api/linked-roles/start",
            )
        )
    action_buttons.append(
        ui.Button(
            label="Đăng ký Schema Metadata (Officer - 1 lần)",
            emoji="⚙️",
            style=discord.ButtonStyle.secondary,
            custom_id="tnclab:lr_register",
        )
    )

    url_note = (
        f"• **URL xác thực:** `{dashboard_url}/api/linked-roles/start`"
        if dashboard_url
        else "• ⚠️ _Chưa đặt biến môi trường `DASHBOARD_URL` trên Render của TNC-Chatbot nên nút liên kết OAuth2 tạm ẩn._"
    )

    container = ui.Container(
        ui.TextDisplay(
            "## 🛡️ TNC ALBION PASSPORT — DISCORD LINKED ROLES\n"
            "Gắn **Huy hiệu xác thực chính chủ của Discord** hiện ngay trên Profile thành viên với 4 chỉ số thực:\n"
            "1. **Verified TNC** — Đã liên kết IGN qua `/registertnc`\n"
            "2. **Siphoned Points** — Đọc trực tiếp từ bảng SP thật\n"
            "3. **PvP Fame (M)** — Đồng bộ từ Albion Gameinfo Asia\n"
            "4. **Core Ready** — Đạt mốc thành viên Core TNC\n\n"
            f"{url_note}"
        ),
        ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ui.ActionRow(*action_buttons),
        ui.TextDisplay(
            "-# 📌 Sau khi đồng bộ xong: bấm **Tên Server TNC → Linked Roles** để kích hoạt huy hiệu hiển thị trên Profile."
        ),
        accent_colour=discord.Colour(0x10B981),
    )
    view.add_item(container)
    return view


# ==============================================================================
# COG CHÍNH: /tnclab
# ==============================================================================
class WowLabCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._state_lock = asyncio.Lock()

    tnclab_group = app_commands.Group(
        name="tnclab",
        description="Khu vực thử nghiệm giao diện mới TNC LAB (chỉ Officer/Admin)",
    )

    async def _require_officer(self, interaction: discord.Interaction) -> bool:
        if is_officer(interaction.user):
            return True
        await interaction.response.send_message(
            "⛔ Lệnh này chỉ dành cho **Officer / Admin** quản trị TNC LAB.",
            ephemeral=True,
        )
        return False

    async def _post_v2_cards_to_channel(self, channel: discord.TextChannel) -> None:
        state = await load_lab_state()
        snapshot = await read_siphoned_snapshot_readonly()

        sp_png = await fetch_og_card_png("sp_board")
        sp_view = build_sp_leaderboard_view(snapshot, has_image=bool(sp_png))
        if sp_png:
            await channel.send(
                view=sp_view,
                file=discord.File(io.BytesIO(sp_png), filename="tnc_sp_board.png"),
            )
        else:
            await channel.send(view=sp_view)

        comp_png = await fetch_og_card_png("comp_sheet")
        wr_view = build_war_room_view(state, has_image=bool(comp_png))
        if comp_png:
            await channel.send(
                view=wr_view,
                file=discord.File(io.BytesIO(comp_png), filename="tnc_comp_sheet.png"),
            )
        else:
            await channel.send(view=wr_view)

        await channel.send(view=build_utc_objective_view(state))

    @tnclab_group.command(
        name="setup",
        description="Tạo Category ẩn TNC LAB + 3 kênh thử nghiệm và đăng sẵn giao diện mẫu",
    )
    async def setup_cmd(self, interaction: discord.Interaction):
        if not await self._require_officer(interaction):
            return
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ Chỉ dùng được trong server Discord.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        async with self._state_lock:
            state = await load_lab_state()

            overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
            }
            if guild.me:
                overwrites[guild.me] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    manage_channels=True,
                    attach_files=True,
                    embed_links=True,
                )
            for role in guild.roles:
                if role.name.lower() in OFFICER_ROLE_NAMES or role.permissions.administrator:
                    overwrites[role] = discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                    )

            category = (
                guild.get_channel(int(state["category_id"]))
                if state.get("category_id") and str(state["category_id"]).isdigit()
                else None
            )
            if not isinstance(category, discord.CategoryChannel):
                category = await guild.create_category(
                    name="🧪 TNC LAB (Preview)",
                    overwrites=overwrites,
                    reason="Tạo khu vực thử nghiệm giao diện TNC LAB ẩn cho Officer",
                )
                state["category_id"] = str(category.id)

            channel_specs = [
                ("components_v2", "lab-components-v2", "Trải nghiệm giao diện Components V2 & Infographic PNG"),
                ("activity_app", "lab-activity-app", "Trải nghiệm Mini-App Discord Activity chạy ngay trong Discord"),
                ("linked_roles", "lab-linked-roles", "Trải nghiệm Huy hiệu Linked Roles xác thực TNC"),
            ]
            resolved_channels: dict[str, discord.TextChannel] = {}
            for key, ch_name, topic in channel_specs:
                existing_id = state["channels"].get(key)
                ch = (
                    guild.get_channel(int(existing_id))
                    if existing_id and str(existing_id).isdigit()
                    else None
                )
                if not isinstance(ch, discord.TextChannel):
                    ch = await guild.create_text_channel(
                        name=ch_name,
                        category=category,
                        topic=topic,
                        overwrites=overwrites,
                        reason="Tạo kênh thử nghiệm TNC LAB",
                    )
                    state["channels"][key] = str(ch.id)
                resolved_channels[key] = ch

            await save_lab_state(state)

        await self._post_v2_cards_to_channel(resolved_channels["components_v2"])
        await resolved_channels["activity_app"].send(view=build_activity_launch_view())
        await resolved_channels["linked_roles"].send(view=build_linked_roles_view())

        await interaction.followup.send(
            "✅ **Đã dựng xong khu vực ẩn `🧪 TNC LAB (Preview)` (từ TNC-Chatbot)!**\n"
            f"• Components V2 + Infographic: {resolved_channels['components_v2'].mention}\n"
            f"• Discord Activity Mini-App: {resolved_channels['activity_app'].mention}\n"
            f"• Huy hiệu Linked Roles: {resolved_channels['linked_roles'].mention}\n\n"
            "_(Chỉ Officer/Admin nhìn thấy Category này. Dùng `/tnclab cleanup` khi muốn dọn gọn.)_",
            ephemeral=True,
        )

    @tnclab_group.command(name="post_v2", description="Gửi lại 3 thẻ Components V2 mẫu vào kênh hiện tại")
    async def post_v2_cmd(self, interaction: discord.Interaction):
        if not await self._require_officer(interaction):
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ Hãy chạy trong một kênh text.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._post_v2_cards_to_channel(interaction.channel)
        await interaction.followup.send("✅ Đã đăng 3 thẻ Components V2 mẫu vào kênh này.", ephemeral=True)

    @tnclab_group.command(name="post_activity", description="Gửi bảng mở TNC Mini-App (Discord Activity) vào kênh hiện tại")
    async def post_activity_cmd(self, interaction: discord.Interaction):
        if not await self._require_officer(interaction):
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ Hãy chạy trong một kênh text.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.channel.send(view=build_activity_launch_view())
        await interaction.followup.send("✅ Đã đăng bảng mở TNC Mini-App.", ephemeral=True)

    @tnclab_group.command(name="post_linked_roles", description="Gửi bảng Linked Roles TNC vào kênh hiện tại")
    async def post_linked_roles_cmd(self, interaction: discord.Interaction):
        if not await self._require_officer(interaction):
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ Hãy chạy trong một kênh text.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.channel.send(view=build_linked_roles_view())
        await interaction.followup.send("✅ Đã đăng bảng Linked Roles TNC.", ephemeral=True)

    @tnclab_group.command(name="cleanup", description="Xóa sạch Category & 3 kênh thử nghiệm do /tnclab setup tạo ra")
    async def cleanup_cmd(self, interaction: discord.Interaction):
        if not await self._require_officer(interaction):
            return
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ Chỉ dùng được trong server Discord.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        deleted_names: list[str] = []

        async with self._state_lock:
            state = await load_lab_state()
            for key in ("components_v2", "activity_app", "linked_roles"):
                cid = state["channels"].get(key)
                if cid and str(cid).isdigit():
                    ch = guild.get_channel(int(cid))
                    if isinstance(ch, discord.TextChannel):
                        deleted_names.append(f"#{ch.name}")
                        try:
                            await ch.delete(reason="Dọn dẹp kênh thử nghiệm TNC LAB")
                        except discord.HTTPException:
                            pass
                state["channels"][key] = None

            cat_id = state.get("category_id")
            if cat_id and str(cat_id).isdigit():
                cat = guild.get_channel(int(cat_id))
                if isinstance(cat, discord.CategoryChannel):
                    deleted_names.append(cat.name)
                    try:
                        await cat.delete(reason="Dọn dẹp Category TNC LAB")
                    except discord.HTTPException:
                        pass
            state["category_id"] = None
            await save_lab_state(state)

        summary = ", ".join(deleted_names) if deleted_names else "không có kênh nào đang tồn tại"
        await interaction.followup.send(f"🧹 Đã dọn gọn TNC LAB ({summary}).", ephemeral=True)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id") or "")
        if not custom_id.startswith("tnclab:"):
            return

        if custom_id == "tnclab:launch_activity":
            try:
                await interaction.response.launch_activity()
            except discord.HTTPException as exc:
                dashboard_url = _get_dashboard_url()
                fallback_line = f"\n🌐 Hoặc mở thử bản Web Preview tại: {dashboard_url}/activity" if dashboard_url else ""
                await interaction.response.send_message(
                    "⚠️ Không thể mở Discord Activity trực tiếp (hãy kiểm tra đã bật **Activities** & **URL Mapping `/`** "
                    f"trong Discord Developer Portal của **TNC-Chatbot** chưa).\nChi tiết: `{exc}`{fallback_line}",
                    ephemeral=True,
                )
            return

        if custom_id == "tnclab:sp_me":
            await interaction.response.defer(ephemeral=True, thinking=True)
            profile = await read_member_profile_readonly(str(interaction.user.id))
            snapshot = await read_siphoned_snapshot_readonly()
            ign_lower = (profile.get("ign") or "").lower() if profile else ""
            my_points = 0
            my_rank = None
            for idx, row in enumerate(snapshot["rows"], start=1):
                uid = row["user_id"]
                if uid == str(interaction.user.id) or (ign_lower and uid.lower() == ign_lower):
                    my_points = row["silver_pieces"]
                    my_rank = idx
                    break
            card = build_personal_profile_view(
                interaction.user.display_name,
                profile,
                sp_points=my_points,
                sp_rank=my_rank,
            )
            await interaction.followup.send(view=card, ephemeral=True)
            return

        if custom_id == "tnclab:sp_refresh":
            await interaction.response.defer()
            snapshot = await read_siphoned_snapshot_readonly()
            sp_png = await fetch_og_card_png("sp_board")
            view = build_sp_leaderboard_view(snapshot, has_image=bool(sp_png))
            if interaction.message:
                if sp_png:
                    await interaction.message.edit(
                        view=view,
                        attachments=[discord.File(io.BytesIO(sp_png), filename="tnc_sp_board.png")],
                    )
                else:
                    await interaction.message.edit(view=view, attachments=[])
            return

        if custom_id in {"tnclab:wr_select", "tnclab:wr_leave", "tnclab:wr_reset", "tnclab:wr_refresh"}:
            if custom_id == "tnclab:wr_reset" and not is_officer(interaction.user):
                await interaction.response.send_message(
                    "⛔ Chỉ Officer/Admin mới được reset bảng War Room Sandbox.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer()
            err_msg = None
            async with self._state_lock:
                state = await load_lab_state()
                if custom_id != "tnclab:wr_refresh":
                    action = (
                        "claim"
                        if custom_id == "tnclab:wr_select"
                        else "leave"
                        if custom_id == "tnclab:wr_leave"
                        else "reset"
                    )
                    values = data.get("values") or []
                    chosen_slot = str(values[0]) if values else ""
                    avatar_url = (
                        interaction.user.display_avatar.url
                        if getattr(interaction.user, "display_avatar", None)
                        else None
                    )
                    state, err_msg = apply_war_room_mutation(
                        state,
                        action=action,
                        actor_id=str(interaction.user.id),
                        actor_name=interaction.user.display_name,
                        actor_avatar=avatar_url,
                        is_actor_officer=is_officer(interaction.user),
                        slot_id=chosen_slot,
                    )
                    if not err_msg:
                        await save_lab_state(state)

            if err_msg:
                await interaction.followup.send(f"⚠️ {err_msg}", ephemeral=True)
                return

            comp_png = await fetch_og_card_png("comp_sheet")
            wr_view = build_war_room_view(state, has_image=bool(comp_png))
            if interaction.message:
                if comp_png:
                    await interaction.message.edit(
                        view=wr_view,
                        attachments=[discord.File(io.BytesIO(comp_png), filename="tnc_comp_sheet.png")],
                    )
                else:
                    await interaction.message.edit(view=wr_view, attachments=[])
            return

        if custom_id in {"tnclab:obj_node", "tnclab:obj_chest", "tnclab:obj_vortex"}:
            await interaction.response.defer()
            preset = {
                "tnclab:obj_node": ("💎 Node 8.4 (Test)", 15 * 60),
                "tnclab:obj_chest": ("📦 Large Chest (Test)", 25 * 60),
                "tnclab:obj_vortex": ("🌀 Vortex Gold (Test)", 35 * 60),
            }[custom_id]
            async with self._state_lock:
                state = await load_lab_state()
                opens_ts = int(time.time()) + preset[1]
                state["objectives"].insert(
                    0,
                    {
                        "id": f"obj-{opens_ts}",
                        "label": preset[0],
                        "reported_by": interaction.user.display_name,
                        "opens_at_ts": opens_ts,
                    },
                )
                state["objectives"] = state["objectives"][:5]
                await save_lab_state(state)
            if interaction.message:
                await interaction.message.edit(view=build_utc_objective_view(state))
            return

        if custom_id == "tnclab:lr_register":
            if not is_officer(interaction.user):
                await interaction.response.send_message(
                    "⛔ Chỉ Officer/Admin mới được đăng ký Schema Metadata Linked Roles.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            app_id = str(self.bot.application_id or bot_config.DISCORD_CLIENT_ID or "").strip()
            token = (os.getenv("DISCORD_TOKEN") or bot_config.TOKEN or "").strip()
            if not app_id or not token:
                await interaction.followup.send(
                    "❌ Thiếu `application_id` hoặc `DISCORD_TOKEN` để đăng ký Linked Roles Metadata.",
                    ephemeral=True,
                )
                return

            url = f"https://discord.com/api/v10/applications/{app_id}/role-connections/metadata"
            headers = {
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
            }
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.put(
                        url,
                        headers=headers,
                        json=LINKED_ROLE_METADATA_SCHEMA,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        if resp.status == 200:
                            await interaction.followup.send(
                                "✅ **Đã đăng ký 4 chỉ số Linked Roles Metadata cho TNC-Chatbot thành công!**\n"
                                "Bây giờ bạn có thể vào **Server Settings → Roles → Tạo Role thử nghiệm → tab Links** "
                                "để chọn App **TNC-Chatbot** và bấm nút **Kết nối & Đồng bộ Huy Hiệu TNC** ở trên!",
                                ephemeral=True,
                            )
                        else:
                            body = (await resp.text())[:300]
                            await interaction.followup.send(
                                f"❌ Discord từ chối đăng ký metadata (HTTP {resp.status}): `{body}`",
                                ephemeral=True,
                            )
            except Exception as exc:
                await interaction.followup.send(f"❌ Lỗi kết nối Discord API: `{exc}`", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(WowLabCog(bot))

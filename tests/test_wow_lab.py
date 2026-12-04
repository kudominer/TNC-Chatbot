import asyncio
import os
import sys
from types import SimpleNamespace
from unittest import mock

import discord

BOT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot")
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

for _k in ("DASHBOARD_URL", "WEBHOOK_SECRET", "DISCORD_CLIENT_ID"):
    os.environ[_k] = ""

from cogs import wow_lab  # noqa: E402


def _make_role(name: str):
    return SimpleNamespace(name=name)


def _make_interaction(roles: list[str], *, user_id: int = 1001, display_name: str = "Tester"):
    response = SimpleNamespace(
        send_message=mock.AsyncMock(),
        defer=mock.AsyncMock(),
        launch_activity=mock.AsyncMock(),
    )
    followup = SimpleNamespace(send=mock.AsyncMock())
    user = SimpleNamespace(
        id=user_id,
        display_name=display_name,
        roles=[_make_role(r) for r in roles],
        display_avatar=SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png"),
    )
    return SimpleNamespace(
        user=user,
        guild=None,
        channel=None,
        message=None,
        type=discord.InteractionType.component,
        data={},
        response=response,
        followup=followup,
    )


def test_normalize_lab_state_preserves_claims_and_returns_10_slots():
    normalized = wow_lab.normalize_lab_state({
        "category_id": 12345,
        "channels": {"components_v2": 222},
        "war_room": {
            "title": "Test CTA",
            "slots": [
                {
                    "slotId": "p1-tank-1",
                    "assigneeId": "u1",
                    "assigneeName": "MainTanker",
                    "assigneeAvatar": None,
                    "claimedAt": "2026-12-05T00:00:00Z",
                }
            ],
        },
    })

    assert normalized["category_id"] == "12345"
    assert normalized["channels"]["components_v2"] == "222"
    assert len(normalized["war_room"]["slots"]) == 10
    tank = next(s for s in normalized["war_room"]["slots"] if s["slotId"] == "p1-tank-1")
    assert tank["assigneeId"] == "u1"
    assert tank["assigneeName"] == "MainTanker"


def test_war_room_claim_switch_conflict_leave_and_reset():
    state = wow_lab.create_default_lab_state()

    state, err = wow_lab.apply_war_room_mutation(
        state,
        action="claim",
        actor_id="u1",
        actor_name="Alpha",
        actor_avatar=None,
        is_actor_officer=False,
        slot_id="p1-tank-1",
    )
    assert err is None
    assert state["war_room"]["slots"][0]["assigneeId"] == "u1"

    _, conflict = wow_lab.apply_war_room_mutation(
        state,
        action="claim",
        actor_id="u2",
        actor_name="Beta",
        actor_avatar=None,
        is_actor_officer=False,
        slot_id="p1-tank-1",
    )
    assert conflict is not None and "Alpha" in conflict

    state, err = wow_lab.apply_war_room_mutation(
        state,
        action="claim",
        actor_id="u1",
        actor_name="Alpha",
        actor_avatar=None,
        is_actor_officer=False,
        slot_id="p2-dps-1",
    )
    assert err is None
    assert state["war_room"]["slots"][0]["assigneeId"] is None
    dps = next(s for s in state["war_room"]["slots"] if s["slotId"] == "p2-dps-1")
    assert dps["assigneeId"] == "u1"

    _, reset_err = wow_lab.apply_war_room_mutation(
        state,
        action="reset",
        actor_id="u2",
        actor_name="Beta",
        actor_avatar=None,
        is_actor_officer=False,
    )
    assert reset_err is not None

    state, reset_err = wow_lab.apply_war_room_mutation(
        state,
        action="reset",
        actor_id="admin1",
        actor_name="Officer",
        actor_avatar=None,
        is_actor_officer=True,
    )
    assert reset_err is None
    assert all(s["assigneeId"] is None for s in state["war_room"]["slots"])


def test_components_v2_views_serialize_cleanly():
    state = wow_lab.create_default_lab_state()
    snapshot = {
        "last_update": "2026-12-05 00:00",
        "total_members": 2,
        "total_points": 350,
        "rows": [
            {"user_id": "Kudo", "silver_pieces": 200},
            {"user_id": "Nam", "silver_pieces": 150},
        ],
    }

    views = [
        wow_lab.build_sp_leaderboard_view(snapshot, has_image=False),
        wow_lab.build_sp_leaderboard_view(snapshot, has_image=True),
        wow_lab.build_personal_profile_view("Kudo", {"ign": "KudoIGN", "region": "Asia"}, sp_points=200, sp_rank=1),
        wow_lab.build_war_room_view(state, has_image=False),
        wow_lab.build_war_room_view(state, has_image=True),
        wow_lab.build_utc_objective_view(state),
        wow_lab.build_activity_launch_view(),
        wow_lab.build_linked_roles_view(),
    ]

    for v in views:
        payload = v.to_components()
        assert isinstance(payload, list) and len(payload) >= 1
        assert v.has_components_v2() is True


def test_fetch_og_card_returns_none_without_network_when_unconfigured():
    with (
        mock.patch.object(wow_lab.bot_config, "DASHBOARD_URL", ""),
        mock.patch.object(wow_lab.bot_config, "WEBHOOK_SECRET", ""),
    ):
        result = asyncio.run(wow_lab.fetch_og_card_png("sp_board"))
    assert result is None


def test_non_officer_blocked_from_setup_and_admin_buttons():
    bot = SimpleNamespace(application_id=123456)
    cog = wow_lab.WowLabCog(bot)

    inter = _make_interaction(["Member"])
    asyncio.run(cog.setup_cmd.callback(cog, inter))
    inter.response.send_message.assert_awaited_once()
    assert "Officer" in inter.response.send_message.call_args.args[0]

    inter_lr = _make_interaction(["Member"])
    inter_lr.data = {"custom_id": "tnclab:lr_register"}
    asyncio.run(cog.on_interaction(inter_lr))
    inter_lr.response.send_message.assert_awaited_once()
    assert "Officer" in inter_lr.response.send_message.call_args.args[0]


def test_launch_activity_button_invokes_native_launch_activity():
    bot = SimpleNamespace(application_id=123456)
    cog = wow_lab.WowLabCog(bot)

    inter = _make_interaction(["Officer"])
    inter.data = {"custom_id": "tnclab:launch_activity"}
    asyncio.run(cog.on_interaction(inter))
    inter.response.launch_activity.assert_awaited_once()


def test_cleanup_only_deletes_recorded_lab_channels():
    bot = SimpleNamespace(application_id=123456)
    cog = wow_lab.WowLabCog(bot)

    lab_ch = mock.MagicMock(spec=discord.TextChannel)
    lab_ch.name = "lab-components-v2"
    lab_ch.delete = mock.AsyncMock()

    unrelated_ch = mock.MagicMock(spec=discord.TextChannel)
    unrelated_ch.name = "siphoned-points"
    unrelated_ch.delete = mock.AsyncMock()

    lab_cat = mock.MagicMock(spec=discord.CategoryChannel)
    lab_cat.name = "🧪 TNC LAB (Preview)"
    lab_cat.delete = mock.AsyncMock()

    channels_map = {111: lab_ch, 999: unrelated_ch, 555: lab_cat}
    guild = SimpleNamespace(get_channel=lambda cid: channels_map.get(cid))

    inter = _make_interaction(["Officer"])
    inter.guild = guild

    saved_state = wow_lab.create_default_lab_state()
    saved_state["category_id"] = "555"
    saved_state["channels"]["components_v2"] = "111"

    with (
        mock.patch.object(wow_lab, "load_lab_state", mock.AsyncMock(return_value=saved_state)),
        mock.patch.object(wow_lab, "save_lab_state", mock.AsyncMock(return_value=True)) as save_mock,
    ):
        asyncio.run(cog.cleanup_cmd.callback(cog, inter))

    lab_ch.delete.assert_awaited_once()
    lab_cat.delete.assert_awaited_once()
    unrelated_ch.delete.assert_not_awaited()
    save_mock.assert_awaited_once()
    assert save_mock.call_args.args[0]["category_id"] is None

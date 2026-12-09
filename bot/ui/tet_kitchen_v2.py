from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import discord

from bot.database.models import UserTetInventory
from bot.ui.tet_v2 import send_tet_ephemeral
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    guild_icon_url,
    user_avatar_url,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.cogs.tet_kitchen import TetKitchen

IngredientKey = Literal["la_dong", "gao_nep", "lat_tre", "dau_xanh", "thit_mo"]
TradeReceiveKey = Literal[
    "la_dong", "gao_nep", "lat_tre", "dau_xanh", "thit_mo", "mooncoin"
]
RecipeKey = Literal["hop_mut", "banh_chung", "mam_co"]


@dataclass(frozen=True, slots=True)
class IngredientMeta:
    key: IngredientKey
    emoji: str
    rarity_key: str


INGREDIENT_CATALOG: dict[IngredientKey, IngredientMeta] = {
    "la_dong": IngredientMeta("la_dong", "🌿", "tet.kitchen.rarity_common"),
    "gao_nep": IngredientMeta("gao_nep", "🍚", "tet.kitchen.rarity_common"),
    "lat_tre": IngredientMeta("lat_tre", "🎋", "tet.kitchen.rarity_common"),
    "dau_xanh": IngredientMeta("dau_xanh", "🫘", "tet.kitchen.rarity_rare"),
    "thit_mo": IngredientMeta("thit_mo", "🥩", "tet.kitchen.rarity_epic"),
}


@dataclass(frozen=True, slots=True)
class RecipeSpec:
    key: RecipeKey
    emoji: str
    ingredients: dict[IngredientKey, int]
    crafted_req: dict[Literal["hop_mut", "banh_chung"], int]
    reward_coins: int
    reward_xp: int
    reward_tickets: int
    reward_chef_points: int


TET_RECIPES: dict[RecipeKey, RecipeSpec] = {
    "hop_mut": RecipeSpec(
        key="hop_mut",
        emoji="🍬",
        ingredients={"la_dong": 2, "gao_nep": 1},
        crafted_req={},
        reward_coins=50_000,
        reward_xp=250,
        reward_tickets=0,
        reward_chef_points=10,
    ),
    "banh_chung": RecipeSpec(
        key="banh_chung",
        emoji="🟩",
        ingredients={
            "la_dong": 2,
            "gao_nep": 2,
            "dau_xanh": 1,
            "thit_mo": 1,
            "lat_tre": 2,
        },
        crafted_req={},
        reward_coins=300_000,
        reward_xp=1_000,
        reward_tickets=1,
        reward_chef_points=100,
    ),
    "mam_co": RecipeSpec(
        key="mam_co",
        emoji="👑",
        ingredients={"thit_mo": 1},
        crafted_req={"banh_chung": 3, "hop_mut": 2},
        reward_coins=1_500_000,
        reward_xp=5_000,
        reward_tickets=5,
        reward_chef_points=500,
    ),
}


def ingredient_label(key: str, lang: str = DEFAULT_LANGUAGE) -> str:
    if key == "mooncoin":
        return t(lang, "tet.kitchen.item_mooncoin")
    return t(lang, f"tet.kitchen.ing.{key}")


def can_craft_recipe(inv: UserTetInventory, recipe: RecipeSpec) -> bool:
    for ing_key, qty in recipe.ingredients.items():
        if inv.ingredients.get(ing_key, 0) < qty:
            return False
    for dish_key, qty in recipe.crafted_req.items():
        if int(getattr(inv, dish_key, 0)) < qty:
            return False
    return True


def _format_recipe_cost(inv: UserTetInventory, recipe: RecipeSpec, lang: str) -> str:
    parts: list[str] = []
    for dish_key, req in recipe.crafted_req.items():
        have = int(getattr(inv, dish_key, 0))
        mark = "✅" if have >= req else "❌"
        label = t(lang, f"tet.kitchen.dish.{dish_key}")
        parts.append(f"{mark} {label} `{have}/{req}`")
    for ing_key, req in recipe.ingredients.items():
        have = inv.ingredients.get(ing_key, 0)
        mark = "✅" if have >= req else "❌"
        label = ingredient_label(ing_key, lang)
        parts.append(f"{mark} {label} `{have}/{req}`")
    return " · ".join(parts)


def build_tet_inventory_view(
    user: discord.abc.User,
    inv: UserTetInventory,
    *,
    vip_role_id: int | None = None,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    ing_lines = [
        f"• {ingredient_label(k, lang)} ({t(lang, meta.rarity_key)}): **`{inv.ingredients.get(k, 0):,}`**"
        for k, meta in INGREDIENT_CATALOG.items()
    ]
    dish_section = t(
        lang,
        "tet.kitchen.dishes_summary",
        hop_mut=f"{inv.hop_mut:,}",
        banh_chung=f"{inv.banh_chung:,}",
        mam_co=f"{inv.mam_co:,}",
        tickets=f"{inv.raffle_tickets:,}",
        chef_points=f"{inv.chef_points:,}",
    )
    vip_line = (
        f"\n👑 **Role VIP Tết:** <@&{vip_role_id}>"
        if vip_role_id
        else ""
    )
    recipes_section = t(lang, "tet.kitchen.recipes_guide") + vip_line
    return ComponentV2Factory.build_card(
        title=t(lang, "tet.kitchen.bag_title"),
        subtitle=t(lang, "tet.kitchen.bag_subtitle", user=user.display_name),
        sections=["\n".join(ing_lines), dish_section, recipes_section],
        thumbnail_url=user_avatar_url(user),
        accent_color=V2Palette.TET_RED,
        footer_text=t(lang, "tet.kitchen.drop_hint"),
        brand="Moonys Xuân Đinh Mùi 2027",
        lang=lang,
    )


class _CraftDishButton(discord.ui.Button["BepLuaView"]):
    def __init__(
        self,
        recipe_key: RecipeKey,
        label: str,
        emoji: str,
        *,
        disabled: bool,
    ) -> None:
        style = (
            discord.ButtonStyle.primary
            if recipe_key == "mam_co"
            else (
                discord.ButtonStyle.success
                if recipe_key == "banh_chung"
                else discord.ButtonStyle.secondary
            )
        )
        super().__init__(
            label=clamp_text(label, 80),
            emoji=emoji,
            style=style,
            disabled=disabled,
        )
        self.recipe_key: RecipeKey = recipe_key

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_craft(interaction, self.recipe_key)


class BepLuaView(BaseV2LayoutView):
    def __init__(
        self,
        cog: TetKitchen,
        guild: discord.Guild,
        user: discord.abc.User,
        inv: UserTetInventory,
        *,
        lang: str = DEFAULT_LANGUAGE,
        status_banner: str | None = None,
    ) -> None:
        super().__init__(author_id=user.id, lang=lang, timeout=240.0)
        self.cog = cog
        self.guild = guild
        self.user = user
        self.inv = inv
        self.status_banner = status_banner
        self.rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await send_tet_ephemeral(
            interaction,
            title=t(self.lang, "errors.action_unavailable"),
            body=t(self.lang, "v2.err.owner_only"),
            accent_color=int(V2Palette.WARNING),
        )
        return False

    def rebuild(self) -> None:
        self.clear_items()
        stock_text = " · ".join(
            f"{meta.emoji} `{self.inv.ingredients.get(k, 0):,}`"
            for k, meta in INGREDIENT_CATALOG.items()
        )
        dish_text = (
            f"🍬 `{self.inv.hop_mut:,}` · "
            f"🟩 `{self.inv.banh_chung:,}` · "
            f"👑 `{self.inv.mam_co:,}` · "
            f"🎫 `{self.inv.raffle_tickets:,}` · "
            f"🔥 **{self.inv.chef_points:,}** điểm"
        )
        recipe_lines = [
            (
                f"**{t(self.lang, 'tet.kitchen.btn.hop_mut')}**\n"
                f"• Cần: {_format_recipe_cost(self.inv, TET_RECIPES['hop_mut'], self.lang)}\n"
                f"• Thưởng: `+50,000 MC` · `+250 EXP` · `+10 điểm Đầu Bếp`"
            ),
            (
                f"**{t(self.lang, 'tet.kitchen.btn.banh_chung')}**\n"
                f"• Cần: {_format_recipe_cost(self.inv, TET_RECIPES['banh_chung'], self.lang)}\n"
                f"• Thưởng: `+300,000 MC` · `+1,000 EXP` · `+1 🎫 Vé Quay Thưởng` · `+100 điểm`"
            ),
            (
                f"**{t(self.lang, 'tet.kitchen.btn.mam_co')}**\n"
                f"• Cần: {_format_recipe_cost(self.inv, TET_RECIPES['mam_co'], self.lang)}\n"
                f"• Thưởng: `+1,500,000 MC` · `+5,000 EXP` · `+5 🎫 Vé Quay Thưởng` · `+500 điểm`"
            ),
        ]
        sections: list[str] = []
        if self.status_banner:
            sections.append(self.status_banner)
        sections.append(
            f"📦 **Kho Nguyên Liệu:** {stock_text}\n🍽️ **Thành Phẩm:** {dish_text}"
        )
        sections.append("\n\n".join(recipe_lines))

        row = discord.ui.ActionRow(
            _CraftDishButton(
                "hop_mut",
                t(self.lang, "tet.kitchen.btn.hop_mut"),
                "🍬",
                disabled=not can_craft_recipe(self.inv, TET_RECIPES["hop_mut"]),
            ),
            _CraftDishButton(
                "banh_chung",
                t(self.lang, "tet.kitchen.btn.banh_chung"),
                "🟩",
                disabled=not can_craft_recipe(self.inv, TET_RECIPES["banh_chung"]),
            ),
            _CraftDishButton(
                "mam_co",
                t(self.lang, "tet.kitchen.btn.mam_co"),
                "👑",
                disabled=not can_craft_recipe(self.inv, TET_RECIPES["mam_co"]),
            ),
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "tet.kitchen.hearth_title"),
                subtitle=t(self.lang, "tet.kitchen.hearth_subtitle"),
                sections=sections,
                thumbnail_url=user_avatar_url(self.user),
                accent_color=int(V2Palette.TET_GOLD),
                footer_text=t(self.lang, "tet.kitchen.drop_hint"),
                brand="Moonys Xuân Đinh Mùi 2027",
                action_rows=[row],
            )
        )

    async def handle_craft(
        self, interaction: discord.Interaction, recipe_key: RecipeKey
    ) -> None:
        try:
            outcome = await self.cog.craft_recipe_for_user(
                self.guild, interaction.user, recipe_key
            )
        except Problem as exc:
            await send_tet_ephemeral(
                interaction,
                title=t(self.lang, "tet.kitchen.hearth_title"),
                body=t(self.lang, exc.key, **exc.params),
                accent_color=int(V2Palette.WARNING),
            )
            return

        self.inv = outcome.inventory
        vip_note = (
            f"\n👑 **Đặc quyền VIP Tết:** Bạn đã được trao role <@&{outcome.granted_vip_role_id}>!"
            if outcome.granted_vip_role_id
            else ""
        )
        self.status_banner = t(
            self.lang,
            "tet.kitchen.craft_success",
            dish=t(self.lang, f"tet.kitchen.dish.{recipe_key}"),
            coins=f"{outcome.coins_rewarded:,}",
            xp=f"{outcome.xp_rewarded:,}",
            tickets=outcome.tickets_rewarded,
            points=outcome.points_rewarded,
            balance=f"{outcome.wallet_after:,}",
        ) + vip_note
        self.rebuild()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class _AcceptTradeButton(discord.ui.Button["TetTradeView"]):
    def __init__(self, label: str) -> None:
        super().__init__(
            label=clamp_text(label, 80),
            emoji="✅",
            style=discord.ButtonStyle.success,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_decision(interaction, accept=True)


class _DeclineTradeButton(discord.ui.Button["TetTradeView"]):
    def __init__(self, label: str) -> None:
        super().__init__(
            label=clamp_text(label, 80),
            emoji="❌",
            style=discord.ButtonStyle.danger,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_decision(interaction, accept=False)


class TetTradeView(BaseV2LayoutView):
    def __init__(
        self,
        cog: TetKitchen,
        guild: discord.Guild,
        sender: discord.Member,
        receiver: discord.Member,
        give_item: IngredientKey,
        give_amount: int,
        receive_item: TradeReceiveKey,
        receive_amount: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=receiver.id, lang=lang, timeout=60.0)
        self.cog = cog
        self.guild = guild
        self.sender = sender
        self.receiver = receiver
        self.give_item: IngredientKey = give_item
        self.give_amount = give_amount
        self.receive_item: TradeReceiveKey = receive_item
        self.receive_amount = receive_amount
        self.resolved = False
        self.message: Any = None
        self._build_state()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.receiver.id:
            return True
        await send_tet_ephemeral(
            interaction,
            title=t(self.lang, "tet.trade.title"),
            body=t(self.lang, "tet.trade.err_not_receiver"),
            accent_color=int(V2Palette.WARNING),
        )
        return False

    def _offer_text(self) -> str:
        return t(
            self.lang,
            "tet.trade.offer_body",
            sender=self.sender.mention,
            receiver=self.receiver.mention,
            give_qty=f"{self.give_amount:,}",
            give_label=ingredient_label(self.give_item, self.lang),
            recv_qty=f"{self.receive_amount:,}",
            recv_label=ingredient_label(self.receive_item, self.lang),
        )

    def _build_state(
        self,
        *,
        status_line: str | None = None,
        accent: int | None = None,
        finished: bool = False,
    ) -> None:
        self.clear_items()
        sections = [self._offer_text()]
        if status_line:
            sections.append(status_line)
        rows = (
            []
            if finished
            else [
                discord.ui.ActionRow(
                    _AcceptTradeButton(t(self.lang, "tet.trade.btn_accept")),
                    _DeclineTradeButton(t(self.lang, "tet.trade.btn_decline")),
                )
            ]
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "tet.trade.title"),
                sections=sections,
                thumbnail_url=user_avatar_url(self.sender),
                accent_color=accent if accent is not None else int(V2Palette.TET_GOLD),
                brand="Moonys Xuân Đinh Mùi 2027",
                action_rows=rows,
            )
        )

    async def handle_decision(
        self, interaction: discord.Interaction, *, accept: bool
    ) -> None:
        if self.resolved:
            return
        if not accept:
            self.resolved = True
            self.stop()
            self._build_state(
                status_line=t(
                    self.lang, "tet.trade.declined", user=self.receiver.mention
                ),
                accent=int(V2Palette.DANGER),
                finished=True,
            )
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        try:
            await self.cog.execute_trade(
                guild_id=self.guild.id,
                sender_id=self.sender.id,
                receiver_id=self.receiver.id,
                give_item=self.give_item,
                give_amount=self.give_amount,
                receive_item=self.receive_item,
                receive_amount=self.receive_amount,
            )
        except Problem as exc:
            self.resolved = True
            self.stop()
            self._build_state(
                status_line=f"❌ {t(self.lang, exc.key, **exc.params)}",
                accent=int(V2Palette.DANGER),
                finished=True,
            )
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        self.resolved = True
        self.stop()
        self._build_state(
            status_line=t(
                self.lang,
                "tet.trade.accepted",
                sender=self.sender.mention,
                receiver=self.receiver.mention,
            ),
            accent=int(V2Palette.SUCCESS),
            finished=True,
        )
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def on_timeout(self) -> None:
        if self.resolved:
            return
        self.resolved = True
        self._build_state(
            status_line=t(self.lang, "tet.trade.expired"),
            accent=int(V2Palette.SLATE),
            finished=True,
        )
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                pass


def build_top_chef_view(
    *,
    guild: discord.Guild,
    records: list[UserTetInventory],
    caller_inv: UserTetInventory,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    medals = ("🥇", "🥈", "🥉")
    ranked = [r for r in records if r.chef_points > 0][:10]
    lines: list[str] = []
    for idx, rec in enumerate(ranked):
        rank_badge = medals[idx] if idx < 3 else f"`#{idx + 1}`"
        member = guild.get_member(rec.id)
        name = (
            discord.utils.escape_markdown(member.display_name)
            if member is not None
            else f"<@{rec.id}>"
        )
        lines.append(
            f"{rank_badge} {name} — **{rec.chef_points:,}** điểm · "
            f"🟩 `{rec.banh_chung:,}` · 👑 `{rec.mam_co:,}` · 🎫 `{rec.raffle_tickets:,}`"
        )
    body = "\n".join(lines) if lines else t(lang, "tet.chef.empty")
    caller_line = t(
        lang,
        "tet.chef.caller_summary",
        points=f"{caller_inv.chef_points:,}",
        banh_chung=f"{caller_inv.banh_chung:,}",
        mam_co=f"{caller_inv.mam_co:,}",
        tickets=f"{caller_inv.raffle_tickets:,}",
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "tet.chef.title"),
        sections=[body, caller_line],
        thumbnail_url=guild_icon_url(guild),
        accent_color=V2Palette.TET_GOLD,
        brand="Moonys Xuân Đinh Mùi 2027",
        lang=lang,
    )

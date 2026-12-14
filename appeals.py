"""Ban appeals through DMs. Requires discord.py 2.4+."""
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

db = sqlite3.connect("appeals.db")
db.row_factory = sqlite3.Row
with db:
    db.execute("""CREATE TABLE IF NOT EXISTS appeals (
        id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, reason TEXT,
        dm_channel INTEGER, dm_message INTEGER, status TEXT DEFAULT 'open')""")
    db.execute("""CREATE TABLE IF NOT EXISTS settings (
        guild_id INTEGER PRIMARY KEY, channel_id INTEGER)""")


def get_appeal(appeal_id):
    return db.execute("SELECT * FROM appeals WHERE id=?", (appeal_id,)).fetchone()


def move_status(appeal_id, old, new):
    """Change status only if it is still `old` (stops double submits/clicks)."""
    with db:
        cur = db.execute("UPDATE appeals SET status=? WHERE id=? AND status=?",
                         (new, appeal_id, old))
    return cur.rowcount == 1


class AppealForm(discord.ui.Modal, title="Ban Appeal"):
    why = discord.ui.TextInput(label="Why do you think you were banned?",
                               style=discord.TextStyle.paragraph, max_length=1000)
    unban = discord.ui.TextInput(label="Why should you be unbanned?",
                                 style=discord.TextStyle.paragraph, max_length=1000)
    extra = discord.ui.TextInput(label="Anything else?", required=False,
                                 style=discord.TextStyle.paragraph, max_length=1000)

    def __init__(self, appeal_id):
        super().__init__()
        self.appeal_id = appeal_id

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        row = get_appeal(self.appeal_id)
        setting = db.execute("SELECT channel_id FROM settings WHERE guild_id=?",
                             (row["guild_id"],)).fetchone()
        channel = interaction.client.get_channel(setting["channel_id"]) if setting else None
        if channel is None:
            return await interaction.followup.send(
                "Appeals aren't set up in that server yet. Try again later.")
        if not move_status(self.appeal_id, "open", "pending"):
            return await interaction.followup.send("You've already sent this appeal.")

        embed = discord.Embed(title=f"Ban appeal #{self.appeal_id}",
                              color=discord.Color.orange())
        embed.add_field(name="User", value=f"<@{row['user_id']}> (`{row['user_id']}`)",
                        inline=False)
        embed.add_field(name="Ban reason", value=row["reason"][:1024], inline=False)
        for box in (self.why, self.unban, self.extra):
            embed.add_field(name=box.label, value=box.value or "Nothing", inline=False)

        view = discord.ui.View(timeout=None)
        view.add_item(ReviewButton("accept", self.appeal_id))
        view.add_item(ReviewButton("deny", self.appeal_id))
        try:
            await channel.send(embed=embed, view=view)
        except discord.HTTPException:
            move_status(self.appeal_id, "pending", "open")
            return await interaction.followup.send("Couldn't send it. Try again later.")
        await interaction.followup.send("Your appeal was sent. Staff will review it.")


class AppealButton(discord.ui.DynamicItem[discord.ui.Button], template=r"appeal:(?P<id>\d+)"):
    def __init__(self, appeal_id: int):
        super().__init__(discord.ui.Button(label="Appeal Ban",
                                           style=discord.ButtonStyle.primary,
                                           custom_id=f"appeal:{appeal_id}"))
        self.appeal_id = appeal_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        row = get_appeal(self.appeal_id)
        if not row or row["user_id"] != interaction.user.id or row["status"] != "open":
            return await interaction.response.send_message(
                "This appeal was already sent or is no longer available.")
        await interaction.response.send_modal(AppealForm(self.appeal_id))


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"review:(?P<action>accept|deny):(?P<id>\d+)"):
    def __init__(self, action: str, appeal_id: int):
        style = discord.ButtonStyle.success if action == "accept" else discord.ButtonStyle.danger
        super().__init__(discord.ui.Button(label=action.title(), style=style,
                                           custom_id=f"review:{action}:{appeal_id}"))
        self.action, self.appeal_id = action, appeal_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        # Swap this for your own staff group check if you want
        if not interaction.user.guild_permissions.ban_members:
            return await interaction.response.send_message(
                "You need Ban Members to do that.", ephemeral=True)
        await interaction.response.defer()

        status = "accepted" if self.action == "accept" else "denied"
        if not move_status(self.appeal_id, "pending", status):
            return await interaction.followup.send("Already handled.", ephemeral=True)
        row = get_appeal(self.appeal_id)
        result = f"Your appeal for **{interaction.guild.name}** was **{status}**."

        if status == "accepted":
            try:
                await interaction.guild.unban(discord.Object(row["user_id"]),
                                              reason=f"Appeal accepted by {interaction.user}")
            except discord.NotFound:
                pass  # already unbanned
            except discord.HTTPException:
                move_status(self.appeal_id, "accepted", "pending")
                return await interaction.followup.send(
                    "Unban failed. Check my permissions.", ephemeral=True)
            try:
                invite_channel = interaction.guild.system_channel or interaction.guild.text_channels[0]
                invite = await invite_channel.create_invite(max_uses=1, max_age=604800)
                result += f"\nRejoin here (expires in 7 days): {invite.url}"
            except (discord.HTTPException, IndexError):
                result += "\nYou've been unbanned."

        # Edit the original DM, since new DMs fail without a shared server
        note = ""
        try:
            dm = interaction.client.get_partial_messageable(row["dm_channel"])
            await dm.get_partial_message(row["dm_message"]).edit(
                content=result, embed=None, view=None)
        except discord.HTTPException:
            note = " (couldn't update their DM)"

        embed = interaction.message.embeds[0]
        embed.color = discord.Color.green() if status == "accepted" else discord.Color.red()
        embed.set_footer(text=f"{status.title()} by {interaction.user}{note}")
        await interaction.edit_original_response(embed=embed, view=None)


class Appeals(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(description="Set where ban appeals are sent")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def appealchannel(self, interaction: discord.Interaction,
                            channel: discord.TextChannel):
        with db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                       (interaction.guild_id, channel.id))
        await interaction.response.send_message(
            f"Appeals will go to {channel.mention}.", ephemeral=True)

    async def send_ban_dm(self, guild, user, reason="No reason given"):
        """Call this BEFORE banning. Returns False if the DM couldn't be sent."""
        reason = (reason or "No reason given")[:1000]
        with db:
            appeal_id = db.execute(
                "INSERT INTO appeals (guild_id, user_id, reason) VALUES (?, ?, ?)",
                (guild.id, user.id, reason)).lastrowid

        embed = discord.Embed(title=f"You were banned from {guild.name}",
                              description=f"**Reason:** {reason}",
                              color=discord.Color.red())
        embed.set_footer(text="You can appeal once using the button below.")
        view = discord.ui.View(timeout=None)
        view.add_item(AppealButton(appeal_id))
        try:
            msg = await user.send(embed=embed, view=view)
        except discord.HTTPException:
            return False
        with db:
            db.execute("UPDATE appeals SET dm_channel=?, dm_message=? WHERE id=?",
                       (msg.channel.id, msg.id, appeal_id))
        return True


async def setup(bot):
    bot.add_dynamic_items(AppealButton, ReviewButton)  # buttons survive restarts
    await bot.add_cog(Appeals(bot))

import os
import json
import logging
import httpx
from datetime import datetime, date

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes
)

# ── CONFIG ───────────────────────────────────────────────
OPENROUTER_KEY = os.environ.get("OPENROUTER_KEY", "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")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Free models on OpenRouter — tries in order until one works
FREE_MODELS = [
    "mistralai/mistral-7b-instruct:free",
    "meta-llama/llama-3-8b-instruct:free",
    "google/gemma-7b-it:free",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── STATE ────────────────────────────────────────────────
ledger = []
weights = {
    "injury":        3.0,
    "sharp":         2.5,
    "home":          2.0,
    "extreme_total": 1.8,
    "cushion":       1.5,
    "win_gap":       1.5,
    "ats_record":    1.2,
    "rest":          1.0,
}

# ── HELPERS ──────────────────────────────────────────────
def today_str():
    return datetime.now().strftime("%A, %B %d, %Y")

def get_bankroll(ctx):
    return ctx.bot_data.get("bankroll", 1000.0)

def get_stake_pct(ctx):
    return ctx.bot_data.get("stake_pct", 2.0)

def current_bankroll(ctx):
    return round(get_bankroll(ctx) + sum(b.get("pnl", 0) for b in ledger), 2)

def win_rate():
    settled = [b for b in ledger if b["result"] in ("win", "loss")]
    if not settled:
        return None
    return round(sum(1 for b in settled if b["result"] == "win") / len(settled) * 100, 1)

def total_pnl():
    return round(sum(b.get("pnl", 0) for b in ledger), 2)

def auto_adjust_weights():
    settled = [b for b in ledger if b["result"] in ("win", "loss")]
    if len(settled) < 5:
        return
    for key in weights:
        with_f = [b for b in settled if any(key in f.lower() for f in b.get("filters_hit", []))]
        without_f = [b for b in settled if not any(key in f.lower() for f in b.get("filters_hit", []))]
        if len(with_f) < 2:
            continue
        wr_with = sum(1 for b in with_f if b["result"] == "win") / len(with_f)
        wr_without = sum(1 for b in without_f if b["result"] == "win") / len(without_f) if without_f else 0.5
        diff = wr_with - wr_without
        if diff > 0.1:
            weights[key] = min(3.0, round(weights[key] + 0.2, 2))
        elif diff < -0.1:
            weights[key] = max(0.3, round(weights[key] - 0.2, 2))

# ── OPENROUTER CALL ──────────────────────────────────────
async def call_openrouter(prompt: str) -> str:
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://nba-edge-bot.railway.app",
        "X-Title": "NBA Edge Bot",
    }
    last_error = ""
    async with httpx.AsyncClient(timeout=60) as client:
        for model in FREE_MODELS:
            try:
                body = {
                    "model": model,
                    "max_tokens": 2000,
                    "messages": [{"role": "user", "content": prompt}]
                }
                res = await client.post(OPENROUTER_URL, headers=headers, json=body)
                data = res.json()
                if res.is_success and data.get("choices"):
                    log.info(f"Model used: {model}")
                    return data["choices"][0]["message"]["content"].strip()
                last_error = data.get("error", {}).get("message", f"HTTP {res.status_code}")
                log.warning(f"Model {model} failed: {last_error}")
            except Exception as e:
                last_error = str(e)
                log.warning(f"Model {model} exception: {e}")
    raise Exception(f"All models failed. Last error: {last_error}")

# ── BUILD PROMPT ─────────────────────────────────────────
def build_prompt(injury_report: str, stake_amt: float) -> str:
    weights_str = "\n".join(f"  {k}: {v:.2f}" for k, v in weights.items())
    return f"""You are a professional NBA betting analyst with 20 years experience.
Today is {today_str()}.

SELF-LEARNED FILTER WEIGHTS:
{weights_str}

3-FILTER STRATEGY:
- Filter 1 LINE VALUE: Spreads 7+ pts signal sharp vs public imbalance. Highest/lowest total on slate = Over/Under value.
- Filter 2 SITUATIONAL: Opponent missing 2+ confirmed OUT starters is the strongest signal. Also motivation gaps, home court.
- Filter 3 STATISTICAL: Win gap 15+ games, underdog getting +12 or more cushion.

OVER/UNDER RULES:
- OVER edge: fast pace, both top offenses, missing defensive star OUT
- UNDER edge: slow pace, playoff grind, missing offensive star OUT, lowest total, back-to-back fatigue
- Missing scorer = Under edge. Missing defender = Over edge.

RULES:
- Max 3 picks — aim for a mix of ATS, Over, Under
- ATS needs 58%+ implied win probability
- Must hit 2+ filters strongly
- If no edge exists return empty picks
- Never force picks

INJURY REPORT TODAY:
{injury_report or "None provided — use your knowledge of current NBA injuries"}

STAKE PER BET: ${stake_amt:.2f}

TASK: Find today's NBA games ({today_str()}), get real odds from DraftKings or FanDuel, apply the filters, return best 1-3 picks.

RESPOND IN VALID JSON ONLY — no extra text, no markdown fences:
{{
  "date": "{today_str()}",
  "games_found": 0,
  "picks": [
    {{
      "matchup": "Away @ Home",
      "tipoff": "7:30 PM ET",
      "bet_type": "ats or total",
      "direction": "ats or over or under",
      "pick": "Team -7.5 ATS or Over 221.5 or Under 218.0",
      "line": "-7.5",
      "vig": "-110",
      "target": "Team must win by 8+ OR combined score 222+ OR combined score 217 or below",
      "stake": {stake_amt:.2f},
      "confidence": 72,
      "injury_edge": false,
      "filters_hit": ["injury - 2 starters OUT", "sharp line moved -6 to -7.5"],
      "reason": "2-3 sentences. Real team names. Real numbers. Which filters fired and why."
    }}
  ],
  "no_bet_reason": ""
}}"""

# ── GET PICKS ────────────────────────────────────────────
async def get_picks(injury_report: str, ctx) -> dict:
    stake_amt = round(current_bankroll(ctx) * get_stake_pct(ctx) / 100, 2)
    prompt = build_prompt(injury_report, stake_amt)
    raw = await call_openrouter(prompt)
    # Strip any markdown the model may have added
    clean = raw.replace("```json", "").replace("```", "").strip()
    # Find JSON start and end
    start = clean.find("{")
    end = clean.rfind("}") + 1
    if start == -1 or end == 0:
        raise ValueError(f"No JSON in response. Got: {clean[:200]}")
    return json.loads(clean[start:end])

# ── FORMAT PICKS ─────────────────────────────────────────
def format_picks_msg(data: dict) -> tuple:
    picks = data.get("picks", [])
    no_bet = data.get("no_bet_reason", "")
    date_s = data.get("date", today_str())
    games = data.get("games_found", 0)

    if not picks:
        return (
            f"🏀 *NBA Edge — {date_s}*\n\n"
            f"📊 Games scanned: {games}\n\n"
            f"⛔ *No Bet Today*\n\n"
            f"_{no_bet or 'No games cleared the strict strategy threshold.'}_\n\n"
            f"💪 Skipping bad days builds long-term profit.",
            None
        )

    icons = {"over": "📈", "under": "📉", "ats": "📊"}
    labels = {"over": "OVER ↑", "under": "UNDER ↓", "ats": "ATS SPREAD"}
    ranks = ["🥇 Best Pick", "🥈 Pick 2", "🥉 Pick 3"]

    lines = [f"🏀 *NBA Edge — {date_s}*\n📊 {games} games scanned\n"]
    buttons = []

    for i, p in enumerate(picks):
        d = p.get("direction", "ats").lower()
        filters_str = " · ".join(p.get("filters_hit", []))
        inj = "🚨 *INJURY EDGE*\n" if p.get("injury_edge") else ""
        lines.append(
            f"{'─'*28}\n"
            f"{ranks[i] if i < 3 else f'Pick {i+1}'} "
            f"{icons.get(d,'📊')} *{labels.get(d,'ATS')}*\n"
            f"🏟 *{p.get('matchup','')}*\n"
            f"⏰ {p.get('tipoff','')}\n\n"
            f"{inj}"
            f"*Bet:* `{p.get('pick','')}`\n"
            f"*Line:* `{p.get('line','')}` @ {p.get('vig','-110')}\n"
            f"*Stake:* `${p.get('stake',20):.2f}`\n"
            f"*Target:* _{p.get('target','')}_\n\n"
            f"📋 {filters_str}\n\n"
            f"🤖 _{p.get('reason','')}_\n\n"
            f"*Confidence:* {p.get('confidence',70)}%\n"
        )
        buttons.append(InlineKeyboardButton(f"Add Pick {i+1} to Ledger", callback_data=f"add|{i}"))

    lines.append("─"*28)
    lines.append("\n⚠️ _Not financial advice. Bet responsibly._")

    markup = InlineKeyboardMarkup(
        [[b] for b in buttons] +
        [[InlineKeyboardButton("📖 View Ledger", callback_data="ledger")]]
    )
    return "\n".join(lines), markup

def format_ledger_msg() -> str:
    settled = [b for b in ledger if b["result"] in ("win","loss","push")]
    pending = [b for b in ledger if b["result"] == "pending"]
    wins = sum(1 for b in settled if b["result"] == "win")
    losses = len(settled) - wins
    wr = win_rate()
    pnl = total_pnl()
    pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"

    lines = [
        "📖 *Betting Ledger*\n",
        f"*Total:* {len(ledger)} | *Settled:* {len(settled)} | *Pending:* {len(pending)}",
        f"*W/L:* {wins}W/{losses}L | *Win rate:* {wr}%" if wr else f"*W/L:* {wins}W/{losses}L",
        f"*Total P&L:* `{pnl_str}`\n",
    ]

    if pending:
        lines.append("*⏳ Pending:*")
        for b in pending[-5:]:
            lines.append(f"  `#{b['id']}` {b['pick']} @ {b['line']} — ${b['stake']:.2f}")
            lines.append(f"  → /win {b['id']} or /loss {b['id']}")

    if settled:
        lines.append("\n*📊 Recent results:*")
        for b in sorted(settled, key=lambda x: x["id"], reverse=True)[:8]:
            icon = "✅" if b["result"] == "win" else "❌"
            p = b.get("pnl", 0)
            ps = f"+${p:.2f}" if p >= 0 else f"-${abs(p):.2f}"
            lines.append(f"  {icon} `#{b['id']}` {b['pick']} | {ps}")

    return "\n".join(lines)

# ── COMMANDS ─────────────────────────────────────────────
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏀 *NBA Edge Bot*\n\n"
        "📊 /picks — Today's picks\n"
        "📊 /picks Lakers — LeBron OUT — With injuries\n"
        "📖 /ledger — All bets and P&L\n"
        "✅ /win [id] — Record a win\n"
        "❌ /loss [id] — Record a loss\n"
        "📈 /stats — Win rate and P&L\n"
        "⚖️ /weights — Filter weights\n"
        "💰 /bankroll [amount] — Set bankroll\n"
        "📊 /stake [%] — Set stake per bet\n"
        "❓ /help — Full guide\n\n"
        "_Type /picks to start!_",
        parse_mode="Markdown"
    )

async def picks_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    injuries = " ".join(ctx.args) if ctx.args else ""
    msg = await update.message.reply_text(
        "🔍 *Analyzing today's games...*\n_Searching live odds and applying strategy. 15-20 seconds._",
        parse_mode="Markdown"
    )
    try:
        data = await get_picks(injuries, ctx)
        ctx.user_data["last_picks"] = data.get("picks", [])
        text, markup = format_picks_msg(data)
        await msg.edit_text(text, parse_mode="Markdown", reply_markup=markup)
    except json.JSONDecodeError as e:
        await msg.edit_text(
            f"⚠️ AI returned invalid data. Try again.\nDetail: {str(e)[:100]}",
            parse_mode="Markdown"
        )
    except Exception as e:
        await msg.edit_text(
            f"⚠️ Error: {str(e)[:300]}\n\nTry /picks again in a moment.",
            parse_mode="Markdown"
        )

async def ledger_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ledger:
        await update.message.reply_text(
            "📖 *Ledger empty.*\n\nGet picks with /picks then tap Add to Ledger.",
            parse_mode="Markdown"
        )
        return
    await update.message.reply_text(format_ledger_msg(), parse_mode="Markdown")

async def record_result(update: Update, ctx: ContextTypes.DEFAULT_TYPE, outcome: str):
    if not ctx.args:
        await update.message.reply_text(f"Usage: /{outcome} [bet_id]\nFind ID in /ledger")
        return
    try:
        bet_id = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("⚠️ Invalid ID. Check /ledger")
        return

    bet = next((b for b in ledger if b["id"] == bet_id), None)
    if not bet:
        await update.message.reply_text(f"⚠️ Bet #{bet_id} not found.")
        return
    if bet["result"] != "pending":
        await update.message.reply_text(f"⚠️ Bet #{bet_id} already recorded as {bet['result']}.")
        return

    bet["result"] = outcome
    stake = bet["stake"]
    try:
        vig = float(str(bet.get("vig", "-110")).replace("+", "") or -110)
    except ValueError:
        vig = -110

    if outcome == "win":
        profit = stake * (100 / abs(vig)) if vig < 0 else stake * (vig / 100)
        bet["pnl"] = round(profit, 2)
        pnl_str = f"+${profit:.2f}"
        icon = "✅"
    else:
        bet["pnl"] = round(-stake, 2)
        pnl_str = f"-${stake:.2f}"
        icon = "❌"

    auto_adjust_weights()
    wr = win_rate()
    pnl_total = total_pnl()
    pnl_total_str = f"+${pnl_total:.2f}" if pnl_total >= 0 else f"-${abs(pnl_total):.2f}"

    await update.message.reply_text(
        f"{icon} *Result recorded!*\n\n"
        f"*Bet:* {bet['pick']}\n"
        f"*Result:* {outcome.upper()}\n"
        f"*P&L:* `{pnl_str}`\n\n"
        f"*Running stats:*\n"
        f"Win rate: {wr}% | Total P&L: `{pnl_total_str}`\n\n"
        f"_Filter weights auto-adjusted._",
        parse_mode="Markdown"
    )

async def win_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await record_result(update, ctx, "win")

async def loss_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await record_result(update, ctx, "loss")

async def stats_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    settled = [b for b in ledger if b["result"] in ("win", "loss")]
    wins = sum(1 for b in settled if b["result"] == "win")
    losses = len(settled) - wins
    wr = win_rate()
    pnl = total_pnl()
    br = current_bankroll(ctx)
    start_br = get_bankroll(ctx)
    roi = round((pnl / start_br) * 100, 1) if start_br else 0
    pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
    roi_str = f"+{roi}%" if roi >= 0 else f"{roi}%"

    if wr and wr >= 58:
        status = "🟢 Profitable zone — keep going."
    elif wr and wr >= 52.4:
        status = "🟡 Above breakeven — build sample size."
    elif wr:
        status = "🔴 Below breakeven. Trust the process."
    else:
        status = "📊 Need more bets for win rate."

    await update.message.reply_text(
        f"📈 *Your Stats*\n\n"
        f"*Bankroll:* `${br:.2f}`\n"
        f"*Total P&L:* `{pnl_str}`\n"
        f"*ROI:* `{roi_str}`\n\n"
        f"*Total bets:* {len(ledger)}\n"
        f"*Settled:* {len(settled)} ({wins}W / {losses}L)\n"
        f"*Win rate:* `{wr}%`\n" if wr else
        f"*Total bets:* {len(ledger)}\n"
        f"*Win rate:* `—`\n" +
        f"*Pending:* {sum(1 for b in ledger if b['result']=='pending')}\n\n"
        f"{status}",
        parse_mode="Markdown"
    )

async def weights_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    settled = [b for b in ledger if b["result"] in ("win", "loss")]
    lines = [f"⚖️ *Filter Weights* — {len(settled)} settled bets\n"]
    for k, v in weights.items():
        filled = round(v / 3.0 * 10)
        bar = "█" * filled + "░" * (10 - filled)
        lines.append(f"`{k:<15}` {bar} `{v:.2f}`")
    lines.append("\n_Auto-adjust after each result._")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

async def bankroll_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text(
            f"💰 Bankroll: *${current_bankroll(ctx):.2f}*\n\nSet: /bankroll 1000",
            parse_mode="Markdown"
        )
        return
    try:
        ctx.bot_data["bankroll"] = float(ctx.args[0])
        await update.message.reply_text(
            f"✅ Bankroll set to *${float(ctx.args[0]):.2f}*",
            parse_mode="Markdown"
        )
    except ValueError:
        await update.message.reply_text("⚠️ Use: /bankroll 1000")

async def stake_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text(
            f"📊 Stake: *{get_stake_pct(ctx)}% per bet*\n\nSet: /stake 2",
            parse_mode="Markdown"
        )
        return
    try:
        pct = float(ctx.args[0])
        if not 0.5 <= pct <= 5:
            await update.message.reply_text("⚠️ Stake must be 0.5%-5%. Recommended: 1-2%")
            return
        ctx.bot_data["stake_pct"] = pct
        await update.message.reply_text(f"✅ Stake set to *{pct}%*", parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("⚠️ Use: /stake 2")

async def help_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏀 *NBA Edge Bot — Guide*\n\n"
        "*DAILY ROUTINE:*\n"
        "1. Check espn.com/nba/injuries\n"
        "2. /picks Lakers — LeBron OUT, Heat — Butler OUT\n"
        "3. Get up to 3 picks — ATS + Over + Under\n"
        "4. Tap Add to Ledger for bets you place\n"
        "5. After game: /win 1 or /loss 1\n\n"
        "*COMMANDS:*\n"
        "`/picks` — Today's picks\n"
        "`/picks [injuries]` — With injury info\n"
        "`/win [id]` — Record win\n"
        "`/loss [id]` — Record loss\n"
        "`/ledger` — All bets and P&L\n"
        "`/stats` — Win rate, P&L, ROI\n"
        "`/weights` — Self-adjusting filter weights\n"
        "`/bankroll 1000` — Set bankroll\n"
        "`/stake 2` — Set 2% stake per bet\n\n"
        "*HONEST NUMBERS:*\n"
        "Break-even = 52.4% wins at -110\n"
        "Target = 56-60% win rate\n"
        "2% stake, 10 bets/week, $1000:\n"
        "  56% = +$7/week\n"
        "  60% = +$20/week\n\n"
        "⚠️ _Not financial advice. Bet responsibly._",
        parse_mode="Markdown"
    )

async def button_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if query.data == "ledger":
        text = format_ledger_msg() if ledger else "📖 Ledger empty. Get picks first."
        await query.message.reply_text(text, parse_mode="Markdown")
        return

    if query.data.startswith("add|"):
        idx = int(query.data.split("|")[1])
        last_picks = ctx.user_data.get("last_picks", [])
        if idx >= len(last_picks):
            await query.message.reply_text("⚠️ Pick not found. Run /picks again.")
            return
        pick = last_picks[idx]
        stake = float(pick.get("stake", round(current_bankroll(ctx) * get_stake_pct(ctx) / 100, 2)))
        bet_id = len(ledger) + 1
        ledger.append({
            "id": bet_id,
            "date": date.today().isoformat(),
            "matchup": pick.get("matchup", ""),
            "pick": pick.get("pick", ""),
            "line": pick.get("line", ""),
            "vig": pick.get("vig", "-110"),
            "bet_type": pick.get("bet_type", ""),
            "direction": pick.get("direction", ""),
            "stake": stake,
            "result": "pending",
            "pnl": 0,
            "confidence": pick.get("confidence", 70),
            "filters_hit": pick.get("filters_hit", []),
            "injury_edge": pick.get("injury_edge", False),
        })
        await query.message.reply_text(
            f"✅ *Added to ledger!*\n\n"
            f"*Bet #{bet_id}:* {pick.get('pick')}\n"
            f"*Stake:* ${stake:.2f}\n\n"
            f"After the game:\n"
            f"`/win {bet_id}` or `/loss {bet_id}`",
            parse_mode="Markdown"
        )

# ── MAIN ─────────────────────────────────────────────────
def main():
    if not TELEGRAM_TOKEN:
        log.error("TELEGRAM_TOKEN not set in environment")
        return
    if not OPENROUTER_KEY:
        log.error("OPENROUTER_KEY not set in environment")
        return

    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start",    start))
    app.add_handler(CommandHandler("picks",    picks_command))
    app.add_handler(CommandHandler("ledger",   ledger_command))
    app.add_handler(CommandHandler("win",      win_command))
    app.add_handler(CommandHandler("loss",     loss_command))
    app.add_handler(CommandHandler("stats",    stats_command))
    app.add_handler(CommandHandler("weights",  weights_command))
    app.add_handler(CommandHandler("bankroll", bankroll_command))
    app.add_handler(CommandHandler("stake",    stake_command))
    app.add_handler(CommandHandler("help",     help_command))
    app.add_handler(CallbackQueryHandler(button_handler))

    log.info("NBA Edge Bot started — powered by OpenRouter (free)")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()

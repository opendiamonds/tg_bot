import logging
import os
import time
import io
import html
import urllib.request
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from google import genai
from google.genai import types
from PIL import Image
from gtts import gTTS
from pydantic import BaseModel, Field
from typing import List, Optional

class UserIntent(BaseModel):
    transcription: str = Field(..., description="這段語音的完整繁體中文逐字稿")
    intent: str = Field(
        ...,
        description="使用者意圖類型：'draw' (生成圖片), 'ppt' (生成簡報), 'add_note' (新增筆記), 'list_notes' (列出筆記), 'search' (搜尋問題), 'chat' (一般對話/其他問答)"
    )
    draw_prompt: Optional[str] = Field(None, description="英文圖片描述 (draw 意圖使用)")
    draw_aspect_ratio: Optional[str] = Field("1:1", description="圖片比例 (1:1, 16:9, 9:16, 4:3, 3:4)")
    ppt_topic: Optional[str] = Field(None, description="簡報主題 (ppt 意圖使用)")
    ppt_theme: Optional[str] = Field("light", description="簡報主題風格：'light' 或 'dark'")
    note_content: Optional[str] = Field(None, description="筆記內容 (add_note 意圖使用)")
    query: Optional[str] = Field(None, description="搜尋或問答的內容 (search 或 chat 意圖使用)")

# 引入本機資料庫與簡報模組
from database import init_db, add_note, get_notes, delete_note, get_setting, set_setting
from ppt_creator import PPTOutline, create_presentation

# 載入環境變數
load_dotenv()

# 設定日誌紀錄
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# 取得 Token 與 API Key
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
IMAGEN_MODEL = os.getenv("IMAGEN_MODEL", "imagen-3.0-generate-002")

# 初始化 Gemini Client
client = None
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)
else:
    logger.warning("未偵測到 GEMINI_API_KEY，AI 功能將無法運作！")

def generate_content_with_fallback(contents, config=None, fallback_models=None):
    """呼叫 Gemini 生成內容，若遇到 503 / 429 等暫時性錯誤，自動重試與使用備用模型。"""
    if fallback_models is None:
        fallback_models = [GEMINI_MODEL, "gemini-2.5-flash", "gemini-1.5-flash", "gemini-2.5-pro", "gemini-1.5-pro"]
    
    models = []
    for m in fallback_models:
        if m and m not in models:
            models.append(m)
            
    last_exception = None
    for model in models:
        for attempt in range(3):
            try:
                logger.info(f"嘗試使用模型 {model} (第 {attempt+1} 次)...")
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=config
                )
                return response
            except Exception as e:
                last_exception = e
                err_str = str(e).lower()
                if any(x in err_str for x in ["503", "unavailable", "429", "limit", "500", "overloaded"]):
                    logger.warning(f"模型 {model} 回傳暫時性錯誤: {e}，等待後重試...")
                    time.sleep(1 + attempt * 1.5)
                    continue
                else:
                    logger.error(f"模型 {model} 發生非暫時性錯誤: {e}，嘗試下一個模型...")
                    break
                    
    logger.error("所有備用模型與重試均已嘗試失敗！")
    raise last_exception

def generate_images_with_friendly_error(prompt: str, aspect_ratio: str = "1:1"):
    """呼叫 Imagen 生成圖片，並針對免費帳戶限制提供友善提示。"""
    try:
        response = client.models.generate_images(
            model=IMAGEN_MODEL,
            prompt=prompt,
            config=dict(number_of_images=1, output_mime_type="image/jpeg", aspect_ratio=aspect_ratio)
        )
        return response
    except Exception as e:
        err_str = str(e).lower()
        if any(x in err_str for x in ["paid plan", "upgrade", "400", "invalid_argument", "permission"]):
            raise Exception(
                "您的 Google AI Studio 帳號目前為免費層 (Free tier)。\n"
                "⚠️ Imagen 圖片生成模型僅對付費方案 (Paid plan) 開放。\n"
                "請至 Google AI Studio (https://aistudio.google.com/) 啟用計費 (Enable billing) 升級為付費帳戶，以解鎖 AI 繪圖功能。"
            )
        raise e

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    welcome_text = (
        f"哈囉 {update.effective_user.first_name}！我是您的 Telegram 智慧小助手。🤖\n\n"
        "目前已升級為 **Lab 6：智慧語音助理與 Google 搜尋 Grounding 整合版**！\n"
        "您可以使用以下強大功能：\n\n"
        "🎙️ **語音助理功能：**\n"
        "• 直接發送語音訊息給我，我會自動幫您轉錄、分析並用語音/文字回覆您！\n"
        "• 可以使用 `/settings` 開啟/關閉「語音回覆模式」。\n\n"
        "🔍 **即時 Google 搜尋模式 (Grounding)：**\n"
        "• 使用 `/search <問題>` 進行網路搜尋與問答。\n"
        "• 可以使用 `/settings` 開啟「全局搜尋模式」，開啟後直接傳送的文字都會自動連網搜尋最新資訊！\n\n"
        "⚙️ **設定選單：**\n"
        "• `/settings` - 調整小助手的運作模式 (搜尋、語音回覆)\n\n"
        "📝 **隨手筆記本功能：**\n"
        "• `/addnote <內容>` - 新增一筆筆記 (例：`/addnote 下午記得買咖啡`)\n"
        "• `/notes` - 查詢筆記清單，可直接點選按鈕進行刪除\n\n"
        "🎨 **圖片生成與修改：**\n"
        "• `/draw [比例] <描述>` - 生成 AI 圖片\n"
        "• 直接上傳圖片並留言 - 進行圖片修改\n\n"
        "📊 **簡報生成：**\n"
        "• `/ppt [light|dark] <主題>` - 生成簡報投影片檔案 (.pptx)"
    )
    await update.message.reply_text(welcome_text)

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    help_text = (
        "💡 **可用指令清單：**\n"
        "• `/start` - 重啟小助手並顯示歡迎說明\n"
        "• `/help` - 顯示指令清單\n"
        "• `/settings` - 開啟機器人偏好設定\n"
        "• `/search <內容>` - 連網搜尋並回答\n"
        "• `/addnote <內容>` - 新增隨手筆記\n"
        "• `/notes` - 列出所有筆記並提供刪除按鈕\n"
        "• `/ppt [light|dark] <主題>` - 生成 PPTX 簡報\n"
        "• `/draw [比例] <描述>` - 生成 AI 圖片\n"
        "• 直接上傳圖片 - 啟動圖片修改流程\n"
        "• `/cancel` - 取消目前的圖片修改操作\n"
        "• 直接傳送文字/語音 - 進行智慧問答 (受設定影響)"
    )
    await update.message.reply_text(help_text)

# --- 設定選單 (Settings Menu) ---

def format_settings_markup(user_id: int) -> InlineKeyboardMarkup:
    """生成偏好設定的 Inline 鍵盤按鈕。"""
    search_mode = get_setting(user_id, "search_mode", "0")
    voice_reply = get_setting(user_id, "voice_reply", "0")
    
    search_label = "🔍 全局搜尋：開啟 ON" if search_mode == "1" else "🔍 全局搜尋：關閉 OFF"
    voice_label = "🔊 語音回覆：開啟 ON" if voice_reply == "1" else "🔊 語音回覆：關閉 OFF"
    
    keyboard = [
        [InlineKeyboardButton(search_label, callback_data="toggle_search")],
        [InlineKeyboardButton(voice_label, callback_data="toggle_voice")],
    ]
    return InlineKeyboardMarkup(keyboard)

async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """顯示設定選單。"""
    user_id = update.effective_user.id
    await update.message.reply_text(
        "⚙️ **小助手個人偏好設定**\n\n"
        "點擊下方按鈕以切換各項功能的運作模式：",
        reply_markup=format_settings_markup(user_id)
    )

async def toggle_setting_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理設定切換的點擊事件。"""
    query = update.callback_query
    await query.answer()
    
    user_id = update.effective_user.id
    data = query.data
    
    if data == "toggle_search":
        current = get_setting(user_id, "search_mode", "0")
        new_val = "1" if current == "0" else "0"
        set_setting(user_id, "search_mode", new_val)
    elif data == "toggle_voice":
        current = get_setting(user_id, "voice_reply", "0")
        new_val = "1" if current == "0" else "0"
        set_setting(user_id, "voice_reply", new_val)
        
    await query.edit_message_reply_markup(reply_markup=format_settings_markup(user_id))

# --- 隨手筆記本 (Note-Taking) ---

def format_notes_message(notes: list) -> tuple:
    text = "📝 <b>您的個人隨手筆記清單：</b>\n\n"
    keyboard = []
    row = []
    
    for idx, (note_id, content, created_at) in enumerate(notes, 1):
        short_content = content[:25] + "..." if len(content) > 25 else content
        escaped_content = html.escape(short_content)
        text += f"<b>{idx}.</b> {escaped_content} <i>({created_at[5:16]})</i>\n"
        
        button = InlineKeyboardButton(f"🗑️ {idx}", callback_data=f"delnote_{note_id}")
        row.append(button)
        if len(row) == 5:
            keyboard.append(row)
            row = []
            
    if row:
        keyboard.append(row)
        
    text += "\n💡 點擊下方對應的數字按鈕可直接<b>刪除</b>該筆記。"
    return text, InlineKeyboardMarkup(keyboard)

async def add_note_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    content = " ".join(context.args)
    
    if not content.strip():
        await update.message.reply_text("❌ 筆記內容不能為空！\n用法：`/addnote <內容>`")
        return
        
    add_note(user_id, content)
    await update.message.reply_text("📝 <b>筆記儲存成功！</b>", parse_mode="HTML")

async def list_notes_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    notes = get_notes(user_id)
    
    if not notes:
        await update.message.reply_text(
            "📝 <b>您目前沒有任何筆記！</b>\n\n使用 <code>/addnote &lt;內容&gt;</code> 來新增第一筆筆記。",
            parse_mode="HTML"
        )
        return
        
    text, reply_markup = format_notes_message(notes)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=reply_markup)

async def delete_note_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    
    user_id = update.effective_user.id
    note_id = int(query.data.split("_")[1])
    success = delete_note(user_id, note_id)
    
    if success:
        notes = get_notes(user_id)
        if not notes:
            await query.edit_message_text(
                "📝 <b>您目前沒有任何筆記！</b>\n\n使用 <code>/addnote &lt;內容&gt;</code> 來新增第一筆筆記。",
                parse_mode="HTML"
            )
        else:
            text, reply_markup = format_notes_message(notes)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=reply_markup)
    else:
        await query.message.reply_text("❌ 刪除筆記失敗，該筆記可能已被刪除。")

# --- 圖片修改與生成 (維持 Lab 4/5 功能) ---

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.user_data.get('state')
    if state == 'waiting_for_edit_prompt':
        uploaded_path = context.user_data.get('uploaded_img_path')
        if uploaded_path and os.path.exists(uploaded_path):
            try:
                os.remove(uploaded_path)
            except Exception:
                pass
        context.user_data.pop('state', None)
        context.user_data.pop('uploaded_img_path', None)
        await update.message.reply_text("🚫 已取消圖片修改操作。")
    else:
        await update.message.reply_text("目前沒有進行中的圖片修改操作。")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    photo_file = await update.message.photo[-1].get_file()
    os.makedirs("outputs", exist_ok=True)
    filename = f"outputs/uploaded_{update.effective_user.id}_{int(time.time())}.jpg"
    await photo_file.download_to_drive(filename)
    
    context.user_data['state'] = 'waiting_for_edit_prompt'
    context.user_data['uploaded_img_path'] = filename
    
    await update.message.reply_text(
        "📸 <b>已收到您的圖片！</b>\n\n"
        "請直接回覆我您想對這張圖進行什麼<b>修改</b>。\n"
        "（例如：<i>「把背景換成粉紅色的櫻花林」</i>）\n\n"
        "如果您想放棄修改，請輸入 /cancel。",
        parse_mode="HTML"
    )

async def process_image_modification(update: Update, context: ContextTypes.DEFAULT_TYPE, user_instruction: str) -> None:
    uploaded_path = context.user_data.get('uploaded_img_path')
    if not uploaded_path or not os.path.exists(uploaded_path):
        await update.message.reply_text("❌ 找不到上傳的圖片快取，請重新上傳！")
        context.user_data.pop('state', None)
        return
        
    status_message = await update.message.reply_text("⏳ 正在使用 Gemini 2.5 Flash 深度分析原圖與修改指令...")
    try:
        img = Image.open(uploaded_path)
        prompt = (
            f"Here is an image uploaded by the user, and they want to modify it with this instruction: \"{user_instruction}\".\n\n"
            f"Tasks:\n"
            f"1. Analyze the original image's main subjects, composition, and style.\n"
            f"2. Incorporate the user's modification request seamlessly.\n"
            f"3. Generate a highly detailed, descriptive English prompt for an Image Generation model (Imagen 3) to generate the final modified image. "
            f"The prompt must preserve the style, mood, and main subject features of the original image.\n"
            f"4. Output ONLY the English prompt. Do not include explanations, introduction, or markdown wrapping."
        )
        
        response = generate_content_with_fallback(contents=[img, prompt])
        detailed_prompt = response.text.strip()
        
        await status_message.edit_text("🎨 圖像分析完成！正在使用 Imagen 3 生成修改後的圖片...")
        
        response_img = generate_images_with_friendly_error(
            prompt=detailed_prompt,
            aspect_ratio="1:1"
        )
        
        if not response_img.generated_images:
            raise Exception("Imagen API 沒有回傳任何圖片。")
            
        await status_message.edit_text("📤 圖片修改完成，正在上傳...")
        for gen_img in response_img.generated_images:
            image_bytes = gen_img.image.image_bytes
            await update.message.reply_photo(
                photo=io.BytesIO(image_bytes),
                caption=(
                    f"✨ **圖片修改完成！**\n\n"
                    f"📝 修改指令：{user_instruction}"
                )
            )
        
    except Exception as e:
        logger.exception("圖片修改過程中發生錯誤")
        await update.message.reply_text(f"❌ 圖片修改失敗，原因：`{str(e)}`")
    finally:
        if os.path.exists(uploaded_path):
            try:
                os.remove(uploaded_path)
            except Exception:
                pass
        context.user_data.pop('state', None)
        context.user_data.pop('uploaded_img_path', None)
        await status_message.delete()

# --- 簡報生成 (維持 Lab 2/5 功能) ---

async def generate_ppt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not client:
        await update.message.reply_text("❌ 伺服器未設定 GEMINI_API_KEY。")
        return

    args = context.args
    if not args:
        await update.message.reply_text("❌ 請輸入簡報主題！\n用法：`/ppt <主題>` 或 `/ppt [light|dark] <主題>`")
        return

    theme = "light"
    first_arg = args[0].lower()
    if first_arg in ["light", "dark"]:
        theme = first_arg
        topic = " ".join(args[1:])
    else:
        topic = " ".join(args)

    if not topic.strip():
        await update.message.reply_text("❌ 請輸入有效的簡報主題！")
        return

    status_message = await update.message.reply_text(f"⏳ 正在規劃『{topic}』的簡報大綱，請稍候...")
    try:
        prompt = (
            f"請針對主題『{topic}』設計一份具有學術或商業價值的簡報大綱與詳細頁面內容。\n"
            f"簡報頁數請規劃在 5 至 8 頁之間。\n"
            f"請務必包含：\n"
            f"1. 首頁 (版面必須設為 'title_slide')。\n"
            f"2. 其他頁面，請根據內容自由調配為標準條列式 ('bullets') 或左右雙欄對比式 ('two_columns')。\n"
            f"3. 內容請以使用者提問的語言 (繁體中文) 回覆，結構必須符合 PPTOutline JSON 格式。"
        )

        response = generate_content_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=PPTOutline,
                temperature=0.7,
            )
        )

        outline = PPTOutline.model_validate_json(response.text)
        await status_message.edit_text("🎨 內容大綱生成完畢！正在為您排版並繪製簡報...")

        prs = create_presentation(outline, theme)
        os.makedirs("outputs", exist_ok=True)
        safe_topic = "".join(c for c in topic if c.isalnum() or c in (" ", "_", "-")).strip()[:20]
        safe_topic = safe_topic.replace(" ", "_")
        filename = f"outputs/{safe_topic}_{theme}_{int(time.time())}.pptx"
        prs.save(filename)

        await status_message.edit_text("📤 簡報排版完成，正在發送檔案...")
        with open(filename, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"{topic}_{theme}.pptx",
                caption=f"✅ 成功為您生成簡報！\n\n主題：{topic}\n風格主題：{theme.upper()}\n總頁數：{len(outline.slides)} 頁"
            )

        await status_message.delete()
        if os.path.exists(filename):
            os.remove(filename)
    except Exception as e:
        logger.exception("生成 PPT 時發生錯誤")
        await status_message.edit_text(f"❌ 簡報生成失敗，錯誤訊息：\n`{str(e)}`")

# --- 圖片生成 (維持 Lab 3/5 功能) ---

async def generate_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not client:
        await update.message.reply_text("❌ 伺服器未設定 GEMINI_API_KEY。")
        return

    args = context.args
    if not args:
        await update.message.reply_text("❌ 請輸入圖片描述！\n用法：`/draw [比例] <描述>`")
        return

    valid_aspect_ratios = ["1:1", "16:9", "9:16", "4:3", "3:4"]
    aspect_ratio = "1:1"
    first_arg = args[0]

    if first_arg in valid_aspect_ratios:
        aspect_ratio = first_arg
        prompt_text = " ".join(args[1:])
    else:
        prompt_text = " ".join(args)

    if not prompt_text.strip():
        await update.message.reply_text("❌ 請輸入有效的圖片描述！")
        return

    status_message = await update.message.reply_text(f"⏳ 正在使用 Imagen 3 生成圖片...")
    try:
        response = generate_images_with_friendly_error(
            prompt=prompt_text,
            aspect_ratio=aspect_ratio
        )

        if not response.generated_images:
            raise Exception("Imagen API 沒有回傳任何圖片。")

        await status_message.edit_text("📤 圖片生成成功，正在上傳...")
        for gen_img in response.generated_images:
            image_bytes = gen_img.image.image_bytes
            await update.message.reply_photo(
                photo=io.BytesIO(image_bytes),
                caption=(
                    f"🎨 **AI 圖片生成完成！**\n\n"
                    f"📝 描述：{prompt_text}\n"
                    f"📐 比例：{aspect_ratio}"
                )
            )
        await status_message.delete()
    except Exception as e:
        logger.exception("生成圖片時發生錯誤")
        await status_message.edit_text(f"❌ 圖片生成失敗，錯誤訊息：\n`{str(e)}`")

# --- 智慧問答與 Google Search Grounding 處理 ---

async def call_gemini_chat(prompt: str, user_id: int, force_search: bool = False) -> str:
    """呼叫 Gemini 進行對話，支援 Google Search 搜尋 Grounding。"""
    search_mode = get_setting(user_id, "search_mode", "0")
    use_search = force_search or (search_mode == "1")
    
    config_args = {
        "system_instruction": "你是一個智慧小助手，請一律以繁體中文（繁體，zh-TW）回答使用者的所有問題與對話。"
    }
    if use_search:
        config_args["tools"] = [{"google_search": {}}]
        
    config = types.GenerateContentConfig(**config_args)
    response = generate_content_with_fallback(
        contents=prompt,
        config=config
    )
    
    reply_text = response.text
    
    # 擷取搜尋來源 (Citations)
    sources = []
    if use_search and response.candidates and response.candidates[0].grounding_metadata:
        metadata = response.candidates[0].grounding_metadata
        if metadata.grounding_chunks:
            for chunk in metadata.grounding_chunks:
                if chunk.web:
                    title = chunk.web.title or "網頁連結"
                    uri = chunk.web.uri
                    sources.append(f"• <a href='{uri}'>{title}</a>")
                    
    if sources:
        unique_sources = list(dict.fromkeys(sources))
        reply_text += "\n\n🔍 **搜尋來源：**\n" + "\n".join(unique_sources)
        
    return reply_text

async def handle_search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理 /search 指令，強制執行連網搜尋。"""
    if not client:
        await update.message.reply_text("❌ 伺服器未設定 GEMINI_API_KEY。")
        return
        
    query = " ".join(context.args)
    if not query.strip():
        await update.message.reply_text("❌ 請輸入您想搜尋的問題！\n用法：`/search <問題>`")
        return
        
    status_message = await update.message.reply_text("🔍 正在連網搜尋並分析資訊，請稍候...")
    try:
        reply = await call_gemini_chat(query, update.effective_user.id, force_search=True)
        await status_message.delete()
        await update.message.reply_text(reply, parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        logger.exception("搜尋問答時發生錯誤")
        await status_message.edit_text(f"❌ 搜尋問答失敗，錯誤：`{str(e)}`")

# --- 語音 & 音訊助理 (Voice Assistant) ---

async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """處理使用者發送的語音或音訊檔案，自動判斷意圖並分流執行繪圖、簡報、筆記、搜尋或一般對話。"""
    if not client:
        await update.message.reply_text("❌ 伺服器未設定 GEMINI_API_KEY。")
        return
        
    user_id = update.effective_user.id
    
    # 判定是語音 (Voice) 還是音訊檔案 (Audio)
    is_voice = bool(update.message.voice)
    audio_obj = update.message.voice if is_voice else update.message.audio
    
    if not audio_obj:
        return
        
    status_message = await update.message.reply_text("⏳ 正在下載您的語音訊息，請稍候...")
    
    try:
        # 下載檔案到本地
        file_obj = await audio_obj.get_file()
        os.makedirs("outputs", exist_ok=True)
        
        # 決定副檔名
        ext = "ogg" if is_voice else (audio_obj.file_name.split(".")[-1] if audio_obj.file_name else "mp3")
        temp_audio_path = f"outputs/voice_{user_id}_{int(time.time())}.{ext}"
        
        await file_obj.download_to_drive(temp_audio_path)
        
        # 讀取音訊 bytes
        with open(temp_audio_path, "rb") as f:
            audio_bytes = f.read()
            
        mime_type = "audio/ogg" if ext.lower() in ["ogg", "oga"] else f"audio/{ext.lower()}"
        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        
        await status_message.edit_text("🎙️ 語音分析中...")
        
        # 意圖分類的 Prompt
        prompt_intent = (
            "請分析這段語音訊息，執行以下任務：\n"
            "1. 完整辨識語音中的內容，寫成繁體中文逐字稿 (放入 transcription 中)。\n"
            "2. 判斷使用者的意圖 (intent)，可選值如下：\n"
            "   - 'draw': 使用者想要畫圖、生成圖片。此時請將使用者的畫圖描述轉化為詳細的英文 Prompt (放入 draw_prompt 中，描述必須生動具體，適合 Imagen 3 圖片模型)，並判斷比例 (draw_aspect_ratio, 可選 '1:1', '16:9', '9:16', '4:3', '3:4'，預設 '1:1')。\n"
            "   - 'ppt': 使用者想要製作簡報、投影片。此時請提取簡報主題 (放入 ppt_topic 中)，並判斷希望的主題色系 (ppt_theme, 可選 'light' 或 'dark'，預設 'light')。\n"
            "   - 'add_note': 使用者想要記筆記、儲存備忘。請提取要記錄的內容 (放入 note_content 中)。\n"
            "   - 'list_notes': 使用者想要看筆記、列出筆記、查詢備忘。\n"
            "   - 'search': 使用者明確想要上網查詢資料、最新的即時新聞或天氣等資訊。提取查詢詞 (放入 query 中)。\n"
            "   - 'chat': 一般對話、閒聊或不屬於上述功能的其他問答問題。將使用者的問題內容放入 query 中。\n"
            "請嚴格按照 UserIntent schema 輸出結構化 JSON。"
        )
        
        intent_data = None
        try:
            response = generate_content_with_fallback(
                contents=[audio_part, prompt_intent],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=UserIntent,
                    temperature=0.2
                )
            )
            intent_data = UserIntent.model_validate_json(response.text)
            logger.info(f"語音意圖解析成功：{intent_data}")
        except Exception as route_err:
            logger.warning(f"語音意圖解析失敗：{route_err}，將退化為一般對話。")
            
        # --- 根據意圖進行分流執行 ---
        if intent_data:
            # 1. 繪圖意圖
            if intent_data.intent == 'draw':
                prompt_text = intent_data.draw_prompt or "a beautiful cat"
                aspect_ratio = intent_data.draw_aspect_ratio or "1:1"
                
                await status_message.edit_text(
                    f"🎙️ **語音辨識**：『{intent_data.transcription}』\n"
                    f"🎨 **意圖偵測**：圖片生成\n"
                    f"📐 **比例**：{aspect_ratio}\n"
                    f"⏳ 正在使用 Imagen 3 產生圖片中，請稍候..."
                )
                
                response_img = generate_images_with_friendly_error(
                    prompt=prompt_text,
                    aspect_ratio=aspect_ratio
                )
                
                if not response_img.generated_images:
                    raise Exception("Imagen API 沒有回傳任何圖片。")
                    
                await status_message.delete()
                for gen_img in response_img.generated_images:
                    await update.message.reply_photo(
                        photo=io.BytesIO(gen_img.image.image_bytes),
                        caption=(
                            f"🎙️ **語音輸入**：『{intent_data.transcription}』\n"
                            f"🎨 **AI 圖片生成完成！**\n"
                            f"📝 英文描述：{prompt_text}\n"
                            f"📐 比例：{aspect_ratio}"
                        )
                    )
                
                if os.path.exists(temp_audio_path):
                    os.remove(temp_audio_path)
                return
                
            # 2. 簡報意圖
            elif intent_data.intent == 'ppt':
                topic = intent_data.ppt_topic or "AI 新時代"
                theme = intent_data.ppt_theme or "light"
                
                await status_message.edit_text(
                    f"🎙️ **語音辨識**：『{intent_data.transcription}』\n"
                    f"📊 **意圖偵測**：簡報生成 (.pptx)\n"
                    f"🎨 **風格**：{theme.upper()}\n"
                    f"⏳ 正在規劃投影片大綱，請稍候..."
                )
                
                prompt_ppt = (
                    f"請針對主題『{topic}』設計一份具有學術或商業價值的簡報大綱與詳細頁面內容。\n"
                    f"簡報頁數請規劃在 5 至 8 頁之間。\n"
                    f"請務必包含：\n"
                    f"1. 首頁 (版面必須設為 'title_slide')。\n"
                    f"2. 其他頁面，請根據內容自由調配為標準條列式 ('bullets') 或左右雙欄對比式 ('two_columns')。\n"
                    f"3. 內容請以繁體中文回覆，結構必須符合 PPTOutline JSON 格式。"
                )
                
                response_ppt = generate_content_with_fallback(
                    contents=prompt_ppt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=PPTOutline,
                        temperature=0.7,
                    )
                )
                
                outline = PPTOutline.model_validate_json(response_ppt.text)
                await status_message.edit_text("🎨 大綱生成完畢！正在排版與繪製投影片...")
                
                prs = create_presentation(outline, theme)
                os.makedirs("outputs", exist_ok=True)
                safe_topic = "".join(c for c in topic if c.isalnum() or c in (" ", "_", "-")).strip()[:20]
                safe_topic = safe_topic.replace(" ", "_")
                filename = f"outputs/{safe_topic}_{theme}_{int(time.time())}.pptx"
                prs.save(filename)
                
                await status_message.edit_text("📤 簡報製作完成，正在發送檔案...")
                with open(filename, "rb") as f:
                    await update.message.reply_document(
                        document=f,
                        filename=f"{topic}_{theme}.pptx",
                        caption=(
                            f"🎙️ **語音輸入**：『{intent_data.transcription}』\n"
                            f"✅ 成功為您生成簡報！\n"
                            f"主題：{topic} | 風格：{theme.upper()} | 總頁數：{len(outline.slides)} 頁"
                        )
                    )
                    
                await status_message.delete()
                if os.path.exists(filename):
                    os.remove(filename)
                if os.path.exists(temp_audio_path):
                    os.remove(temp_audio_path)
                return
                
            # 3. 新增筆記意圖
            elif intent_data.intent == 'add_note':
                note_content = intent_data.note_content or "空白語音筆記"
                add_note(user_id, note_content)
                await status_message.delete()
                await update.message.reply_text(
                    f"🎙️ **語音辨識**：『{intent_data.transcription}』\n"
                    f"📝 **隨手筆記已儲存！**\n"
                    f"內容：{note_content}"
                )
                if os.path.exists(temp_audio_path):
                    os.remove(temp_audio_path)
                return
                
            # 4. 查詢筆記意圖
            elif intent_data.intent == 'list_notes':
                notes = get_notes(user_id)
                await status_message.delete()
                if not notes:
                    await update.message.reply_text(
                        f"🎙️ **語音辨識**：『{intent_data.transcription}』\n"
                        "📝 **您目前沒有任何筆記！**"
                    )
                    return
                text, reply_markup = format_notes_message(notes)
                full_text = f"🎙️ **語音辨識**：『{intent_data.transcription}』\n\n" + text
                await update.message.reply_text(full_text, parse_mode="HTML", reply_markup=reply_markup)
                if os.path.exists(temp_audio_path):
                    os.remove(temp_audio_path)
                return
                
            # 5. 搜尋意圖
            elif intent_data.intent == 'search':
                query = intent_data.query or "今日最新消息"
                await status_message.edit_text(
                    f"🎙️ **語音辨識**：『{intent_data.transcription}』\n"
                    f"🔍 **意圖偵測**：即時連網搜尋\n"
                    f"⏳ 正在搜尋並彙整最新資料..."
                )
                reply = await call_gemini_chat(query, user_id, force_search=True)
                await status_message.delete()
                full_reply = f"🎙️ **語音辨識**：『{intent_data.transcription}』\n\n" + reply
                await update.message.reply_text(full_reply, parse_mode="HTML", disable_web_page_preview=True)
                if os.path.exists(temp_audio_path):
                    os.remove(temp_audio_path)
                return

        # 6. 退化或一般對話意圖 (Chat / Fallback)
        user_query = intent_data.query if (intent_data and intent_data.query) else (intent_data.transcription if intent_data else "語音輸入")
        transcription_text = intent_data.transcription if intent_data else "（語音辨識完成）"
        
        await status_message.edit_text(
            f"🎙️ **語音辨識**：『{transcription_text}』\n"
            f"🤖 正在為您回答，請稍候..."
        )
        
        search_mode = get_setting(user_id, "search_mode", "0")
        config_args = {
            "system_instruction": "你是一個語音助理，請一律使用繁體中文（繁體，zh-TW）回答使用者的所有問題與對話。"
        }
        if search_mode == "1":
            config_args["tools"] = [{"google_search": {}}]
            
        config = types.GenerateContentConfig(**config_args)
        
        # 若意圖解析失敗，則直接傳送音訊與文字 Prompt
        if intent_data:
            response = generate_content_with_fallback(
                contents=user_query,
                config=config
            )
        else:
            response = generate_content_with_fallback(
                contents=[audio_part, "請聆聽這段音訊並對其進行回答，請務必使用繁體中文（zh-TW）回覆。"],
                config=config
            )
            
        reply_text = response.text
        
        # 擷取搜尋來源 (Citations)
        sources = []
        if search_mode == "1" and response.candidates and response.candidates[0].grounding_metadata:
            metadata = response.candidates[0].grounding_metadata
            if metadata.grounding_chunks:
                for chunk in metadata.grounding_chunks:
                    if chunk.web:
                        title = chunk.web.title or "網頁連結"
                        uri = chunk.web.uri
                        sources.append(f"• <a href='{uri}'>{title}</a>")
                        
        if sources:
            unique_sources = list(dict.fromkeys(sources))
            reply_text += "\n\n🔍 **搜尋來源：**\n" + "\n".join(unique_sources)
            
        # 刪除暫存音訊檔
        if os.path.exists(temp_audio_path):
            os.remove(temp_audio_path)
            
        # 檢查是否開啟語音回覆
        voice_reply = get_setting(user_id, "voice_reply", "0")
        
        if voice_reply == "1":
            await status_message.edit_text("🔊 正在為您生成語音回覆，請稍候...")
            clean_text = reply_text
            for s in sources:
                clean_text = clean_text.replace(s, "")
            clean_text = clean_text.replace("🔍 **搜尋來源：**", "").strip()
            if len(clean_text) > 300:
                clean_text = clean_text[:300] + "，後續內容請閱讀文字回覆。"
                
            tts_file_path = f"outputs/tts_{user_id}_{int(time.time())}.mp3"
            tts = gTTS(text=clean_text, lang='zh-TW')
            tts.save(tts_file_path)
            
            await status_message.delete()
            with open(tts_file_path, "rb") as audio:
                await update.message.reply_audio(
                    audio=audio,
                    filename="reply.mp3",
                    caption=f"🎙️ 語音辨識：『{transcription_text}』"
                )
            await update.message.reply_text(reply_text, parse_mode="HTML", disable_web_page_preview=True)
            
            if os.path.exists(tts_file_path):
                os.remove(tts_file_path)
        else:
            await status_message.delete()
            full_reply = f"🎙️ **語音辨識**：『{transcription_text}』\n\n" + reply_text
            await update.message.reply_text(full_reply, parse_mode="HTML", disable_web_page_preview=True)
            
    except Exception as e:
        logger.exception("語音處理過程中發生錯誤")
        await status_message.edit_text(f"❌ 語音處理失敗，原因：`{str(e)}`")
        if 'temp_audio_path' in locals() and os.path.exists(temp_audio_path):
            os.remove(temp_audio_path)

# --- 文字訊息與圖片修改狀態分流 ---

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_state = context.user_data.get('state')
    user_text = update.message.text
    user_id = update.effective_user.id
    
    if user_state == 'waiting_for_edit_prompt':
        await process_image_modification(update, context, user_text)
    else:
        # 一般智慧對話
        if not client:
            # 回覆 Echo
            reply_text = f"收到您的訊息：『{user_text}』\n（這是 Echo 測試，因為未設定 API 金鑰）"
            await update.message.reply_text(reply_text)
            return
            
        status_message = await update.message.reply_text("⏳ 小助手思考中...")
        try:
            reply = await call_gemini_chat(user_text, user_id)
            await status_message.delete()
            await update.message.reply_text(reply, parse_mode="HTML", disable_web_page_preview=True)
        except Exception as e:
            logger.exception("智慧對話時發生錯誤")
            await status_message.edit_text(f"❌ 對話發生錯誤：`{str(e)}`")

# --- 主程式進入點 ---

def main() -> None:
    init_db()
    if not BOT_TOKEN:
        logger.error("錯誤：請確認已在 .env 檔案中設定 TELEGRAM_BOT_TOKEN！")
        return

    application = ApplicationBuilder().token(BOT_TOKEN).build()

    # 註冊基本指令與狀態控制
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("cancel", cancel))
    
    # 筆記本功能
    application.add_handler(CommandHandler("addnote", add_note_command))
    application.add_handler(CommandHandler("notes", list_notes_command))
    application.add_handler(CallbackQueryHandler(delete_note_callback, pattern="^delnote_\\d+$"))
    
    # 設定切換功能
    application.add_handler(CallbackQueryHandler(toggle_setting_callback, pattern="^toggle_"))
    
    # 簡報、圖片與搜尋功能
    application.add_handler(CommandHandler("ppt", generate_ppt))
    application.add_handler(CommandHandler("draw", generate_image))
    application.add_handler(CommandHandler("search", handle_search_command))
    
    # 多模態訊息處理 (圖片、語音、音訊、文字)
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.VOICE, handle_voice_or_audio))
    application.add_handler(MessageHandler(filters.AUDIO, handle_voice_or_audio))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("機器人 (Lab 6 - 最終版) 已啟動，正在接聽訊息...")
    application.run_polling()

if __name__ == "__main__":
    main()

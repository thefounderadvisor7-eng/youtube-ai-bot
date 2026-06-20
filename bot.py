import os
import re
import json
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
import telebot
from telebot import types
import yt_dlp
import whisper
from supabase import create_client, Client

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
GROQ_API_KEY = os.getenv('GROQ_API_KEY')
SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_KEY')
ADMIN_ID = int(os.getenv('ADMIN_ID', '0'))

bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

print("⏳ جاري تحميل نموذج Whisper...")
whisper_model = whisper.load_model("base")
print("✅ تم تحميل Whisper!")

def add_user(user_id, username):
    try:
        supabase.table('users').upsert({
            'user_id': user_id,
            'username': username,
            'premium_expires': None,
            'points': 0,
            'level': 1
        }).execute()
    except Exception as e:
        print(f"Error adding user: {e}")

def is_premium(user_id):
    result = supabase.table('users').select('premium_expires').eq('user_id', user_id).execute()
    if result.data and result.data[0]['premium_expires']:
        expires = datetime.fromisoformat(result.data[0]['premium_expires'].replace('Z', '+00:00'))
        return expires > datetime.now()
    return False

def get_daily_usage(user_id, action='summarize'):
    today = datetime.now().date().isoformat()
    result = supabase.table('user_activity').select('id', count='exact').eq('user_id', user_id).eq('action', action).gte('created_at', today).execute()
    return result.count

def log_usage(user_id, action='summarize', metadata=None):
    data = {'user_id': user_id, 'action': action}
    if metadata:
        data['metadata'] = json.dumps(metadata)
    supabase.table('user_activity').insert(data).execute()

def add_points(user_id, points):
    result = supabase.table('users').select('points').eq('user_id', user_id).execute()
    current_points = result.data[0]['points'] if result.data else 0
    new_points = current_points + points
    new_level = new_points // 100 + 1
    supabase.table('users').update({'points': new_points, 'level': new_level}).eq('user_id', user_id).execute()
    return new_points, new_level

def save_summary(user_id, video_url, video_title, summary):
    supabase.table('summaries').insert({
        'user_id': user_id,
        'video_url': video_url,
        'video_title': video_title,
        'summary': summary,
        'created_at': datetime.now().isoformat()
    }).execute()

def download_audio(video_url):
    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': 'temp_audio.%(ext)s',
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'mp3',
            'preferredquality': '192',
        }],
        'quiet': True
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(video_url, download=True)
        filename = ydl.prepare_filename(info).replace('.webm', '.mp3').replace('.m4a', '.mp3')
        return filename, info.get('title', 'فيديو')

def transcribe_audio(audio_path):
    result = whisper_model.transcribe(audio_path, language='ar')
    return result['segments']

def format_time(seconds):
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"

def call_groq_api(prompt):
    headers = {
        'Authorization': f'Bearer {GROQ_API_KEY}',
        'Content-Type': 'application/json'
    }
    data = {
        'model': 'llama-3.3-70b-versatile',
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0.7
    }
    response = requests.post(
        'https://api.groq.com/openai/v1/chat/completions',
        headers=headers,
        json=data
    )
    return response.json()['choices'][0]['message']['content']

def summarize_video(segments, video_title):
    full_text = ' '.join([seg['text'] for seg in segments])
    prompt = f"""
    أنت مساعد ذكي متخصص في تلخيص فيديوهات YouTube بالعربية والدارجة المغربية.
    عنوان الفيديو: {video_title}
    قم بتلخيص الفيديو التالي بشكل منظم ومفيد:
    {full_text[:8000]}
    المطلوب:
    1. ملخص قصير (2-3 جمل)
    2. النقاط الرئيسية (5-7 نقاط)
    3. الخلاصة النهائية
    استخدم الرموز التعبيرية 🎯 واجعل النص سهل القراءة.
    """
    return call_groq_api(prompt)

@bot.message_handler(commands=['start'])
def start_handler(message):
    user_id = message.from_user.id
    username = message.from_user.username or "unknown"
    add_user(user_id, username)
    welcome_text = f"""
👋 أهلاً بيك فـ **YouTube AI Bot**!
🎯 صيفط ليا أي رابط YouTube ونلخصو ليك.
📊 استخدامك اليوم: {get_daily_usage(user_id)}/3 (مجاني)
💎 Premium: /premium
    """
    bot.send_message(user_id, welcome_text, parse_mode='Markdown')

@bot.message_handler(func=lambda message: 'youtube.com' in message.text or 'youtu.be' in message.text)
def handle_youtube_link(message):
    user_id = message.from_user.id
    video_url = message.text.strip()
    
    if not is_premium(user_id):
        usage = get_daily_usage(user_id)
        if usage >= 3:
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("💎 اشترك فـ Premium", callback_data='buy_premium'))
            bot.send_message(user_id, "⚠️ وصلت للحد اليومي المجاني (3 تلخيصات).\n\n💎 اشترك فـ Premium!", reply_markup=markup)
            return
    
    status_msg = bot.send_message(user_id, "⏳ جاري تحميل الفيديو...")
    
    try:
        bot.edit_message_text("⏳ جاري تحميل الصوت...", user_id, status_msg.message_id)
        audio_path, video_title = download_audio(video_url)
        
        bot.edit_message_text("⏳ جاري تحويل الصوت لنص...", user_id, status_msg.message_id)
        segments = transcribe_audio(audio_path)
        
        bot.edit_message_text("🧠 جاري التلخيص...", user_id, status_msg.message_id)
        summary = summarize_video(segments, video_title)
        
        save_summary(user_id, video_url, video_title, summary)
        points, level = add_points(user_id, 10)
        
        bot.delete_message(user_id, status_msg.message_id)
        
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("💎 اشترك فـ Premium", callback_data='buy_premium'))
        
        bot.send_message(
            user_id,
            f"📹 **{video_title}**\n\n{summary}\n\n⭐ ربحتي 10 نقطة! المستوى: {level}",
            parse_mode='Markdown',
            reply_markup=markup
        )
        
        log_usage(user_id, 'summarize', {'video_url': video_url, 'title': video_title})
        
        if os.path.exists(audio_path):
            os.remove(audio_path)
            
    except Exception as e:
        bot.edit_message_text(f"❌ حدث خطأ: {str(e)}", user_id, status_msg.message_id)

@bot.message_handler(commands=['premium'])
def premium_handler(message):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("💎 اشترك الآن (50 Stars)", callback_data='buy_premium'))
    bot.send_message(message.from_user.id, """
💎 **اشتراك Premium**
✅ تلخيصات غير محدودة
✅ جودة عالية
✅ أولوية في المعالجة
💰 50 Stars/الشهر
🎁 عرض: 7 أيام إضافية مجاناً!
    """, parse_mode='Markdown', reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == 'buy_premium')
def handle_buy_premium(call):
    prices = [types.LabeledPrice(label="Premium - 1 Month", amount=5000)]
    bot.send_invoice(
        chat_id=call.from_user.id,
        title="💎 اشتراك Premium",
        description="تلخيصات غير محدودة",
        provider_token="",
        currency="XTR",
        prices=prices,
        start_parameter="premium",
        payload=f"premium_{call.from_user.id}_30days"
    )

@bot.pre_checkout_query_handler(func=lambda query: True)
def checkout(pre_checkout_query):
    bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@bot.message_handler(content_types=['successful_payment'])
def successful_payment(message):
    user_id = message.from_user.id
    expires = datetime.now() + timedelta(days=37)
    supabase.table('users').update({'premium_expires': expires.isoformat()}).eq('user_id', user_id).execute()
    bot.send_message(user_id, "🎉 **مبروك!** Premium مفعل لمدة 37 يوم! 💎", parse_mode='Markdown')

if __name__ == '__main__':
    print("🚀 البوت خدام!")
    bot.infinity_polling()

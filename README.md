# -MULTI-X-SUPREME

# RADAR MULTI X SUPREME

رادار مراقبة وتحليل العملات الرقمية عبر:
- Bybit
- OKX
- Binance USDⓈ-M

## المميزات
- مراقبة عقود USDT وUSDC الخطية.
- تصنيف العملات حسب حجم التداول.
- تحليل LONG وSHORT.
- EMA 7 / 25 / 99.
- RSI وMACD.
- Volume Ratio وATR.
- CVD وتدفق الصفقات الكبيرة.
- Order Book Imbalance وSpread.
- مقارنة الأسعار بين المنصات.
- تنبيهات Telegram باللغة العربية.
- منع تكرار التنبيهات لفترة محددة.

## التشغيل

Python 3.11

```bash
pip install -r requirements.txt
python radar_multi_x.py
```

## إعداد Telegram

أضف GitHub Actions Secrets:

- TELEGRAM_TOKEN
- TELEGRAM_CHAT_ID

## حدود النظام

- النظام للمراقبة فقط ولا ينفذ صفقات.
- لا يحتاج مفاتيح API خاصة بالمنصات.
- لا يثبت هوية المحافظ أو الحيتان.
- لا يقيس تغير Open Interest أو Funding حالياً.
- لا يضمن توقع ارتفاع العملة خلال 6–24 ساعة.
- الدرجة ليست احتمال ربح مثبتاً.
- GitHub Actions يعمل بدورات مجدولة وليس اتصال WebSocket مستمراً.
- قد تتأخر مواعيد التشغيل المجدولة.
- حفظ حالة التنبيهات عبر Cache غير مضمون الاستمرارية.

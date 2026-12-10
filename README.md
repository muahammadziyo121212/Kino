# Kinohub

Kino/serial katalogi Telegram boti + Web ilova (Telegram Mini App).

## Ishga tushirish (Render)

1. Render dashboard → **New → Web Service** → shu GitHub repo'ni tanlang
   (yoki `render.yaml` orqali avtomatik aniqlanadi).
2. **Environment** bo'limida quyidagilarni qo'shing:
   - `BOT_TOKEN` — @BotFather'dan olingan token
   - `ADMIN_IDS` — sizning Telegram ID'ingiz (bir nechta bo'lsa vergul bilan: `123,456`)
3. Deploy tugagach, Render o'ziga `RENDER_EXTERNAL_HOSTNAME` ni avtomatik beradi —
   shu orqali web ilova manzili (`WEBAPP_URL`) ham o'zi aniqlanadi, qo'shimcha
   sozlash shart emas.
4. Botga `/start` yozing — ishlashi kerak.

## Admin panelga kirish

Bot asosiy menyusida **🗄 Boshqaruv** tugmasi faqat `ADMIN_IDS` ro'yxatidagi
foydalanuvchilarga ko'rinadi.

## Kino qo'shish

Admin panel → 🎬 Kinolar → ➕ Kino yuklash → videoni yuboring. Caption'ga shu
formatda yozsangiz, bitta xabarda saqlanadi:

```
Nomi | Janr | Yil | Tavsif
```

Caption yozmasangiz, bot ketma-ket so'rab oladi.

## Web ilova

Asosiy menyudagi **🌐 Kino katalogi** tugmasi web ilovani ochadi: qidirish,
janr bo'yicha filtr. "Botda ochish" tugmasi foydalanuvchini botga qaytarib,
kinoning o'zini (faylini) botdan yuboradi — Telegram web ilovalari fayl
yubora olmaydi, shuning uchun bu tabiiy ishlash tartibi.

## Hali qo'shilmagan (keyingi bosqich)

- To'lov tizimlari orqali avtomatik Premium sotib olish
- Botdagi reklama bloki (post qilish, ko'rishlar statistikasi)
- Kanalga avtomatik post qilish

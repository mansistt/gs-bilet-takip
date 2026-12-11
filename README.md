# Galatasaray Öncelikli Bilet Takip Sistemi (7/24 Bulut + E-posta)

Bu proje, **Galatasaray resmi bilet duyuruları sayfasını** (`https://www.galatasaray.org/haberler/biletler/115`) **GitHub Actions** üzerinde 7/24 ücretsiz olarak tarar. Yeni bir **öncelikli bilet** (*GSPlus, GSPara, GS Bonus, öncelikli satış/bilet*) duyurusu yayımlandığında size anında e-posta gönderir.

Bilgisayarınız kapalıyken bile bulutta çalışmaya devam eder ve aynı duyuruyu tekrar tekrar göndermez.

---

## Kurulum (5 Dakika)

### 1. GitHub'da Yeni Depo (Repository) Oluşturun
1. [github.com/new](https://github.com/new) adresinden yeni bir repo oluşturun (örneğin `gs-bilet-takip`).
2. **Public (Herkese Açık)** seçin. *(GitHub Actions, Public depolarda sınırsız ve ücretsizdir. E-posta şifreniz GitHub Secrets içinde gizli kalır, kimse göremez.)*
3. Bu klasördeki tüm dosyaları (`.github/workflows/check-tickets.yml`, `monitor.py`, `state.json`, `README.md`) reponuza yükleyin.

### 2. Gmail "Uygulama Şifresi" (App Password) Alın
Normal Gmail şifreniz SMTP için güvenlik nedeniyle çalışmaz; Google'ın 16 haneli tek kullanımlık **Uygulama Şifresi** gerekir:
1. Google Hesabınızda **2 Adımlı Doğrulama**nın açık olduğundan emin olun.
2. [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) adresine gidin.
3. Uygulama adı olarak `GS Bilet Takip` yazıp **Oluştur**'a tıklayın.
4. Ekranda çıkan 16 haneli şifreyi (boşluksuz veya boşluklu fark etmez, boşluksuz kopyalamak daha temizdir) bir yere not edin.

### 3. GitHub Secrets Ayarlarını Ekleyin
Oluşturduğunuz GitHub reposunda:
**Settings → Secrets and variables → Actions → New repository secret** yolunu izleyin ve şu gizli değişkenleri ekleyin:

| Secret Adı | Değer | Zorunlu mu? |
|---|---|---|
| `SMTP_USER` | Gönderici Gmail adresiniz (örn. `adiniz@gmail.com`) | Evet |
| `SMTP_PASS` | 2. adımda aldığınız 16 haneli Uygulama Şifresi | Evet |
| `NOTIFY_EMAIL` | Bildirim gidecek e-posta (boş bırakılırsa `SMTP_USER` adresine gider; birden fazla adres için virgülle ayırın) | Hayır |
| `SMTP_HOST` | Gmail dışı bir servis kullanıyorsanız SMTP sunucusu (varsayılan: `smtp.gmail.com`) | Hayır |
| `SMTP_PORT` | Varsayılan: `465` (SSL) — STARTTLS için `587` | Hayır |

### 4. İlk Testi Yapın
1. GitHub reposunda **Actions** sekmesine gidin.
2. Sol menüden **Galatasaray Öncelikli Bilet Takip** iş akışını seçin.
3. **Run workflow** butonuna tıklayın:
   - Önce **`test_email`** kutucuğunu işaretleyip çalıştırın → Gelen kutunuza test e-postası düştüğünü doğrulayın.
   - Ardından **`test_email` işaretsiz** şekilde bir kez çalıştırın → Mevcut duyurular `state.json` dosyasına kaydedilir (eski duyurular için mail atılmaz). Bundan sonra çıkan **ilk yeni öncelikli bilet duyurusunda** anında e-posta alırsınız.

---

## İsteğe Bağlı Özelleştirmeler

`.github/workflows/check-tickets.yml` dosyasından şunları kolayca değiştirebilirsiniz:
- **Tüm bilet duyurularında haber ver:** `MATCH_MODE: "all_tickets"` yaparsanız "öncelikli" kelimesi geçmese bile her yeni bilet duyurusunda e-posta gelir.
- **Sadece futbol maçları:** `FOOTBALL_ONLY: "true"` yaparsanız basketbol/voleybol bilet duyuruları atlanır.
- **Kontrol sıklığı:** İş akışı `0,10,20,30,40,50 * * * *` ile her 10 dakikada bir saat başından başlayarak (`:00, :10, :20, :30, :40, :50`) kontrol yapar.

---

## Yerel Bilgisayarda Test Etmek (Opsiyonel)

```powershell
python monitor.py --dry-run
```

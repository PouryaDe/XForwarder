# DaggerCore 5.2 DCPI / IPX L3 Tunnel (`DAGGER-DCPI`)

این اسکریپت ترانسپورت **`dcpi` / `ipx`** از هسته **DaggerCore 5.2** (سازگار با وایر-فرمت ۱۴ بایتی `DX` + رمزنگاری `AES-256-GCM` + ماسک جریانی `DCPI` با `SHA-256`) را به‌عنوان یک تونل لایه ۳ (`dcvip<ID>`, `10.94.<ID>.0/30`, `MTU=1280`) روی لینوکس (`amd64` / `arm64`) مدیریت می‌کند.

> **تفکیک وایر-فرمت:** این پروتکل **کاملاً مستقل** از `BACKHAUL/ipx` و `NONE-TUN/ipx` است (آن دو از salt `bifrost-udp-crypto-v1` یا خام استفاده می‌کنند و با `DX` سازگار نیستند).

---

## ویژگی‌ها
- **دانلود باینری لینوکس هنگام نصب:** فایل `daggercore-linux-amd64` یا `daggercore-linux-arm64` به‌صورت خودکار در زمان نصب از گیت‌هاب دانلود و با ELF magic + `SHA256SUMS` اعتبارسنجی می‌شود (هیچ باینری ویندوزی استفاده یا دانلود نمی‌شود).
- **اشتراک باینری بین دو سرور:** پس از نصب روی نود اول (خارج)، پنل باینری را مستقیماً از طریق SSH به نود دوم (ایران) منتقل می‌کند تا نیاز به دانلود مجدد نباشد.
- **حالت پیش‌فرض `icmp` + پشتیبانی از ۷ حامل:** `icmp` (پیش‌فرض پیشنهادی برای عبور از محدودیت IW10/Proto 47)، `gre`، `proto58`، `ipip`، `udp`، `tcp` و `bip`.
- **اینترفیس L3 آماده DSR:** همیشه `virtual_ip` را روی `dcvip<ID>` (`/30`, `MTU=1280`) فعال می‌کند.
- **گارد ایزوله `dcpi/gre`:** در مود `gre` یک جدول مستقل `table ip xfwd_dcpi_<ID>` برای حذف خطاهای `ICMP protocol/port unreachable` سمت مقصد می‌سازد (بدون دست‌زدن به `xfwd_orchestrator` یا `nft flush ruleset`) و هنگام حذف تونل پاک می‌شود.
- **مصرف رم پایین (~15MB)** با سقف `MemoryMax=128M` در `systemd`.

---

## استفاده دستی (CLI)

```bash
# سرور خارج (Kharej) - ICMP + DCPI
sudo bash tunnels/DAGGER-DCPI/dagger-dcpi.sh --non-interactive --action install \
  --id 1 --role kharej --local-ip 198.51.100.10 --remote-ip 203.0.113.20 \
  --ipx-mode icmp --dcpi 1 --direction direct --psk "StrongSecretKey123"

# سرور ایران (Iran) - ICMP + DCPI
sudo bash tunnels/DAGGER-DCPI/dagger-dcpi.sh --non-interactive --action install \
  --id 1 --role iran --local-ip 203.0.113.20 --remote-ip 198.51.100.10 \
  --ipx-mode icmp --dcpi 1 --direction direct --psk "StrongSecretKey123"
```

> در صورت نیاز به آدرس دانلود سفارشی یا فایل محلی از `--binary-url <URL>`، `--repo-url <URL>` یا `--binary-path /path/to/daggercore-linux-amd64` استفاده کنید.

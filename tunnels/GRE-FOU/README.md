# راهنمای جامع تونل `GRE over FOU` (`fou.sh v2.4.0`)

اسکریپت [`fou.sh`](./Tunnels/GRE-FOU/fou.sh) ابزار تخصصی راه‌اندازی، تیونینگ و پایش مالتی‌تونل **GRE over Foo-over-UDP (FOU)** با پشتیبانی از `encap-csum`، `nftables` اتمیک (`notrack` + اسپوفینگ جهت‌مند)، کلمپینگ سه‌گانه MSS، زمان‌بندی سخت‌افزار-محور صف‌ها (`mq+fq` / `noqueue` / 4-tuple RSS) و واچ‌داگ دو‌لایه ضدفلپینگ در کرنل لینوکس است.

---

## 📑 فهرست مطالب
1. [ساختار بسته و جایگاه در برابر DPI](#-ساختار-بسته-و-جایگاه-در-برابر-dpi)
2. [بهینه‌سازی‌ها و ویژگی‌های پایداری نسخه `v2.4.0`](#-بهینه‌سازی‌ها-و-ویژگی‌های-پایداری-نسخه-v240)
3. [پیش‌نیازها، پورت‌ها و استاندارد ساب‌نت](#-پیش‌نیازها-پورت‌ها-و-استاندارد-ساب‌نت)
4. [آموزش گام‌به‌گام راه‌اندازی (ایران و خارج)](#-آموزش-گام‌به‌گام-راه‌اندازی-ایران-و-خارج)
5. [بهینه‌سازی و ارتقای یکپارچه تونل‌های قدیمی (گزینه ۱۹)](#-بهینه‌سازی-و-ارتقای-یکپارچه-تونل‌های-قدیمی-گزینه-۱۹)
6. [اتصال تونل به فورواردینگ `NFTables`](#-اتصال-تونل-به-فورواردینگ-nftables)
7. [سیستم پایش و خودترمیمی (Keep-Alive & Watchdog)](#-سیستم-پایش-و-خودترمیمی-keep-alive--watchdog)
8. [دستورات عیب‌یابی و تست در سرور لینوکس](#-دستورات-عیب‌یابی-و-تست-در-سرور-لینوکس)

---

## 🔬 ساختار بسته و جایگاه در برابر DPI

در روش `GRE over FOU`، بسته‌های پروتکل GRE (`ipproto 47`) درون پکت‌های استاندارد `UDP` کپسوله می‌شوند تا مسدودسازی پروتکل ۴۷ در شبکه ایران دور زده شود.

```text
┌──────────────┬──────────────┬───────────────────┬───────────────────┐
│ Outer IPv4   │  Outer UDP   │    GRE Header     │    Inner IPv4     │
│  (20 Bytes)  │  (8 Bytes)   │ (8 Bytes w/ Key)  │ (دیتای اصلی کاربر)│
└──────────────┴──────────────┴───────────────────┴───────────────────┘
```

| معیار | [`GRE over FOU`](./Tunnels/GRE-FOU) | [`IPIP over FOU`](./Tunnels/IPIP-FOU) | [`FakeTCP / Phantun`](./Tunnels/FakeTCP-Phantun) | [`AmneziaWG`](./Tunnels/AmneziaWG) |
| :--- | :--- | :--- | :--- | :--- |
| **پروتکل بیرونی** | UDP (پیش‌فرض: `4500`, `8443`, `1194`, ...) | UDP (`4500`, `8443`, ...) | FakeTCP (`443`, `8443`) | UDP با نویز و رمزنگاری |
| **سربار هدر** | ۳۶ بایت (با GRE Key) | ۲۸ بایت | ۲۰+ بایت | ~۶۰ بایت |
| **امضای ثابت در پیلود** | **دارد** (بایت‌های هدر GRE) | ندارد (شروع مستقیم IPv4) | شبیه ترافیک وب TCP | تصادفی و رمزنگاری‌شده |
| **چندکاناله‌سازی با Key** | **بله (`GRE Key`)** | خیر | خیر | با پورت/کلید |
| **کاربرد پیشنهادی** | سازگاری با زیرساخت قدیمی یا نیاز به GRE Key | مسیرهای UDP استاندارد با کمترین سربار | مسیرهای دارای لیمیت/قطعی UDP | فیلترینگ شدید DPI/AI |

> [!TIP]
> اگر هدف شما صرفاً عبور سبک UDP با کمترین سربار و بدون امضای GRE است، بررسی [تونل `IPIP over FOU`](./Tunnels/IPIP-FOU) را هم در نظر داشته باشید. در مواردی که تصمیم به استفاده از `GRE-FOU` دارید، تنظیمات نسخه `v2.4.0` بیشترین پایداری و کمترین مصرف CPU را فراهم می‌کند.

---

## ⚡ بهینه‌سازی‌ها و ویژگی‌های پایداری نسخه `v2.4.0`

* **صف‌بندی چندصفی بدون قفل (`mq` + `fq` و `noqueue`):**
  * روی کارت شبکه WAN دارای چندین صف TX (مانند `vmxnet3`) از `mq` به همراه `fq` مجزا برای هر صف (`limit 10000-20000`، `buckets 1024-4096`، `flow_limit 1000`) استفاده می‌شود تا از قفل سراسری و `horizon_drops` جلوگیری شود.
  * روی اینترفیس مجازی تونل (`gre*`) از `noqueue` بدون قفل استفاده می‌شود تا دوباره‌صف‌بندی (`double queuing`) و فشار اسپین‌لاک حذف گردد.
* **RSS چهار-تایی سخت‌افزاری + پاک‌سازی هوشمند RPS:**
  * در کارت‌های چندصفی (`RX_QUEUES > 1`) هش سخت‌افزاری `rx-flow-hash udp4 sdfn` فعال می‌شود تا ترافیک FOU (`encap-sport auto`) بین هسته‌ها توزیع شود.
  * زمانی که تعداد صف‌های سخت‌افزاری کمتر از هسته‌های CPU است (`RX_QUEUES < CORES`)، RPS/RFS فعال می‌شود؛ در غیر این صورت (`RX_QUEUES >= CORES`) مقادیر `rps_cpus` و `rps_flow_cnt` به‌صورت فعال به `0` پاک‌سازی می‌شوند تا طوفان IPI بین هسته‌ها و مصرف بالای `ksoftirqd` رخ ندهد.
* **اسپوفینگ جهت‌مند (`DO_IN_SPOOF` / `DO_OUT_SPOOF`) و اولویت تطبیق سریع در `nftables` (`fw_gre_${ID}`):**
  * در حالت اسپوف یک‌طرفه (مانند DSR)، تنها جهت نیازمند تغییر IP بازنویسی می‌شود و از بازنویسی اضافی و محاسبه مجدد Checksum در سمت دیگر جلوگیری می‌گردد.
  * فیلتر `udp dport ${FOU_PORT}` در ابتدای رول‌ها قرار می‌گیرد و `notrack` در هر دو هوک **`prerouting -300`** و **`output -300`** ثبت می‌شود.
  * کلمپینگ مشروط MSS روی هر سه هوک **`fwd_mss` (`forward -150`)**، **`out_mss` (`output -150`)** و **`in_mss` (`input -150`)** برای پوشش کامل ترافیک فورواردی و سرویس‌های محلی (HAProxy/Xray/Nginx).
* **فعال‌سازی `encap-csum` و پورت‌های غیرتراتل:** انتخاب هوشمند پورت‌های استاندارد (`4500, 8443, 1194, ...`) همراه با اعتبارسنجی `ss -Hulnp` و `ip fou show` (از جمله `gue`).
* **بهینه‌سازی سخت‌افزار-محور کرنل (۴ سطح RAM + مقیاس CPU):** تنظیم هوشمند بافرهای TCP/UDP، `netdev_budget`، `dev_weight`، `ip_local_port_range = 20000 65535`، `tcp_base_mss = 1024`، `tcp_frto = 2` و `nf_conntrack_max` در `/etc/sysctl.d/99-xmanager-tunnel.conf` به همراه ثبت دائمی `hashsize` در `/etc/modprobe.d/99-xmanager-conntrack.conf` و ماژول‌ها در `/etc/modules-load.d/99-xmanager-gre.conf`.
* **مدیریت غیرمخرب Offload و Ring Buffer:** بررسی غیرمخرب `ethtool -g` پیش از `ethtool -G`، و روشن نگه‌داشتن `tso/gso/gro` روی WAN با خاموش کردن صرفاً `tx-udp_tnl-segmentation` و `tx-udp_tnl-csum-segmentation` (و خاموش بودن کامل `tso/gso/gro` روی اینترفیس تونل).

---

## ⚙️ پیش‌نیازها، پورت‌ها و استاندارد ساب‌نت

* **ساب‌نت استاندارد پروژه برای GRE-FOU:** `10.80.${TUNNEL_ID}.0/30`
  * آی‌پی سرور ایران: `10.80.${TUNNEL_ID}.1/30`
  * آی‌پی سرور خارج: `10.80.${TUNNEL_ID}.2/30`
  * نام اینترفیس و جدول فایروال: `gre${TUNNEL_ID}` و `fw_gre_${TUNNEL_ID}`
* **ماژول‌های کرنل:** `ip_gre`، `fou`، `tcp_bbr`، `nf_conntrack` (نیازمند کرنل لینوکس `4.3+` برای پشتیبانی از `encap-csum`)
* **محدوده MTU قابل تنظیم:** `1280` تا `1464` (پیش‌فرض پیشنهادی: `1392` با `MSS = 1352`)
* **تست‌های واحد (Unit Tests):** اسکریپت [`test_fou.sh`](./Tunnels/GRE-FOU/test_fou.sh) برای اعتبارسنجی آفلاین منطق پورت، ساب‌نت، تولید اسکریپت، اسپوف جهت‌مند و واچ‌داگ (با اجرای `bash ./Tunnels/GRE-FOU/test_fou.sh`).

> [!IMPORTANT]
> هنگام تغییر `FOU_PORT`، `GRE_KEY` یا `TUN_MTU` باید دقیقاً همین مقادیر در هر دو سمت (ایران و خارج) یکسان تنظیم شوند. برای عملکرد بدون خطای `encap-csum` نیز هر دو سرور باید نسخه جدید را اجرا کنند.

---

## 🚀 آموزش گام‌به‌گام راه‌اندازی (ایران و خارج)

روی هر دو سرور (ایران و خارج) اسکریپت را اجرا کنید:

```bash
cd Tunnels/GRE-FOU
chmod +x fou.sh
sudo ./fou.sh
```

### ۱. مراحل راه‌اندازی در سرور ایران:
1. گزینه **`3) Setup Iran Server`** را انتخاب کنید.
2. شناسه `Tunnel ID` (بین `1` تا `255`) و در صورت نیاز اینترفیس WAN را تایید کنید.
3. آی‌پی عمومی سرور ایران و سرور خارج را وارد کنید.
4. ساب‌نت پیشنهادی (`10.80.${ID}.0/30`) و در صورت نیاز `Local Spoof IP` / `Remote Spoof IP` را وارد نمایید (با زدن Enter اسپوف غیرفعال شده و فقط `notrack` اعمال می‌شود).
5. مقدار `GRE Key`، `Tunnel MTU` (پیش‌فرض `1392`) و `FOU UDP Port` (پیش‌فرض پیشنهادی مثل `4500`) را تایید کنید.

### ۲. مراحل راه‌اندازی در سرور خارج:
1. گزینه **`4) Setup Kharej Server`** را انتخاب کنید.
2. دقیقاً همان `Tunnel ID`، `Tunnel Subnet`، `GRE Key`، `Tunnel MTU` و `FOU UDP Port` را وارد کنید.
3. در صورت استفاده از اسپوفینگ، مقادیر `Local Spoof` و `Remote Spoof` را **برعکس (Swapped)** سمت ایران وارد کنید.

---

## 🔄 بهینه‌سازی و ارتقای یکپارچه تونل‌های قدیمی (گزینه ۱۹)

اگر تونل‌های قدیمی روی سرور دارید یا می‌خواهید بهینه‌سازی‌های کرنل و صف‌بندی `v2.4.0` را بدون حذف و بدون قطعی روی تونل‌های فعال اعمال کنید:

1. اسکریپت [`fou.sh`](./Tunnels/GRE-FOU/fou.sh) را روی **هر دو سرور ایران و خارج** اجرا کنید.
2. گزینه **`19) Optimize Existing Tunnels & Kernel`** را انتخاب کنید.
3. اسکریپت به‌صورت خودکار:
   * از فایل‌های فعلی در `/usr/local/bin/.gre-backup-<timestamp>/` بکاپ می‌گیرد.
   * اسکریپت‌های `up` / `down` / `watchdog` و یونیت‌های systemd را به `v2.4.0` ارتقا می‌دهد.
   * تنظیمات زنده `mq+fq` / `noqueue`، `rx-flow-hash udp4 sdfn`، پاک‌سازی RPS اضافه، `advmss`، جدول اتمیک `nftables` (با `in_mss` و اسپوف جهت‌مند)، پاک‌سازی `conntrack` پورت FOU در دو جهت و `sysctl` متناسب با RAM/CPU سرور را **بدون قطعی** اعمال می‌کند.
   * تنها برای تونل‌هایی که فاقد `encap-csum` هستند پیشنهاد ری‌استارت می‌دهد.

---

## 🔀 اتصال تونل به فورواردینگ `NFTables`

پس از برقراری تونل با `Tunnel ID = 1`، اینترفیس `gre1` ساخته می‌شود و سرور خارج با آی‌پی `10.80.1.2` در دسترس است. برای فوروارد ترافیک کلاینت‌ها به سمت خارج (مطابق الگوی پوشه [`NFTables/`](./NFTables)):

```nftables
# Exclude GRE-FOU UDP port (e.g. 4500) and SSH (22) from client DNAT rules
iifname "eth0" tcp dport { 443, 2083, 8443 } dnat to 10.80.1.2
iifname "eth0" udp dport { 443, 2083, 8443 } dnat to 10.80.1.2
oifname "gre1" masquerade
```

---

## 🛡 سیستم پایش و خودترمیمی (Keep-Alive & Watchdog)

* **سرویس اصلی (`gre-tunnel-[ID].service`):** با `After=network-online.target nftables.service` اجرا می‌شود تا پس از ریبوت توسط `nftables.service` پاک نشود.
* **سرویس Keep-Alive (`gre-keepalive-[ID].service`):** با دستور بهینه `ping -c 12 -i 5 -W 2` هر ۵ ثانیه پکت زنده ارسال می‌کند (۱۲ برابر فورک کمتر نسبت به قبل).
* **تایمر Watchdog (`gre-watchdog-[ID].timer`):** با قفل `flock` در مسیر `/run/xmanager-gre/` و ساختار دولایه:
  * **لایه ۱ (فوری):** در صورت `failed` شدن سرویس، نبود یا DOWN بودن اینترفیس، نبود IPv4، حذف شدن پورت از `ip fou show` یا پاک شدن جدول `fw_gre_[ID]` فوراً بازیابی می‌کند (دارای کنترل Anti-Spam برای جلوگیری از لوپ).
  * **لایه ۲ (هوشمند):** در قطعی مسیر راه دور، پس از ۳ خطای متوالی با زمان‌سنج تصاعدی (**Cooldown: 60s → 120s → 300s**) ری‌استارت می‌کند تا در اختلال‌های موقت سرور خارج، اتصالات TCP زنده دچار فلپینگ مداوم نشوند.

---

## 🛠 دستورات عیب‌یابی و تست در سرور لینوکس

```bash
# 1. Inspect GRE-FOU interface, MTU, key, encap-csum, and remote endpoint
ip -d link show gre1

# 2. Verify FOU UDP listener in Linux kernel (must show ipproto 47)
ip fou show

# 3. Verify atomic nftables ruleset (notrack, directional spoof, fwd_mss/out_mss/in_mss)
nft list table ip fw_gre_1

# 4. Verify WAN multi-queue FQ (mq + fq) and lockless tunnel qdisc (noqueue)
tc -s qdisc show dev eth0
tc -s qdisc show dev gre1

# 5. Verify WAN offloads (tso/gso/gro on, udp_tnl_segmentation off) & 4-tuple UDP RSS
ethtool -k eth0 | grep -E 'tcp-segmentation|generic-segmentation|generic-receive|udp_tnl'
ethtool -n eth0 rx-flow-hash udp4 2>/dev/null || true

# 6. Confirm outer FOU UDP traffic bypasses conntrack (should return 0 entries during traffic)
conntrack -L -p udp --dport 4500 2>/dev/null | wc -l

# 7. View tunnel service and watchdog logs
journalctl -u gre-tunnel-1 -n 30 --no-pager
journalctl -t wd-gre1 -n 30 --no-pager
```

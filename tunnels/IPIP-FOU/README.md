# راهنمای جامع تونلینگ `IPIP over FOU` (`ipip-fou.sh v2.4.0`)

اسکریپت [`ipip-fou.sh`](./Tunnels/IPIP-FOU/ipip-fou.sh) ابزار تخصصی راه‌اندازی، تیونینگ و پایش مالتی‌تونل **IPIP over Foo-over-UDP (FOU)** با حذف کامل امضای GRE، پشتیبانی از `encap-csum`، `nftables` اتمیک (`notrack` + اسپوفینگ جهت‌مند)، کلمپینگ سه‌گانه MSS، زمان‌بندی سخت‌افزار-محور صف‌ها (`mq+fq` / `noqueue` / 4-tuple RSS) و واچ‌داگ دو‌لایه ضدفلپینگ در کرنل لینوکس است.

---

## 📑 فهرست مطالب
1. [چرا IPIP over FOU به جای GRE over FOU؟](#-چرا-ipip-over-fou-به-جای-gre-over-fou)
2. [معماری و مقایسه هدر بسته‌ها (Packet Structure)](#-معماری-و-مقایسه-هدر-بسته‌ها)
3. [بهینه‌سازی‌ها و ویژگی‌های پایداری نسخه `v2.4.0`](#-بهینه‌سازی‌ها-و-ویژگی‌های-پایداری-نسخه-v240)
4. [نحوه کارکرد تکنیک IP Spoofing در NFTables](#-نحوه-کارکرد-تکنیک-ip-spoofing-در-nftables)
5. [پیش‌نیازها، پورت‌ها و استاندارد ساب‌نت](#-پیش‌نیازها-پورت‌ها-و-استاندارد-ساب‌نت)
6. [آموزش گام‌به‌گام راه‌اندازی با اسکریپت](#-آموزش-گام‌به‌گام-راه‌اندازی-با-اسکریپت)
7. [بهینه‌سازی و ارتقای یکپارچه تونل‌های قدیمی (گزینه ۱۹)](#-بهینه‌سازی-و-ارتقای-یکپارچه-تونل‌های-قدیمی-گزینه-۱۹)
8. [اتصال تونل به سیستم فورواردینگ (NFTables / Nginx)](#-اتصال-تونل-به-سیستم-فورواردینگ)
9. [سیستم پایش و سلامت خودکار (Keep-Alive & Watchdog)](#-سیستم-پایش-و-سلامت-خودکار)
10. [دستورات عیب‌یابی و خطایابی شبکه](#-دستورات-عیب‌یابی-و-خطایابی-شبکه)

---

## ⚡ چرا IPIP over FOU به جای GRE over FOU؟

تونل `FOU` (مخفف Foo-over-UDP) به کرنل لینوکس این امکان را می‌دهد که بسته‌های لایه ۳ شبکه را درون بسته‌های لایه ۴ (`UDP`) کپسوله‌سازی کند. در مقایسه با `GRE over FOU`، کپسوله‌سازی مستقیم IPv4-in-UDP (`ipproto 4`) مزایای زیر را دارد:

| معیار | [`GRE over FOU`](./Tunnels/GRE-FOU) | [`IPIP over FOU`](./Tunnels/IPIP-FOU) |
| :--- | :--- | :--- |
| **پروتکل داخلی (Inner Protocol)** | GRE (`ipproto 47`) | **IPv4 Encapsulation (`ipproto 4`)** |
| **امضای بسته (DPI Fingerprint)** | دارای بایت‌های ثابت هدر GRE | **بدون امضا** (بسته داخلی مستقیماً هدر عادی IPv4 است) |
| **سربار هدر (Header Overhead)** | ۳۶ بایت (با GRE Key) | **فقط ۲۸ بایت** (۲۰ بایت IP + ۸ بایت UDP) |
| **حداکثر MTU پیش‌فرض / قابل تنظیم** | `1392` (`1280` تا `1464`) | **`1400` (`1280` تا `1472`) — کاهش ریسک Fragmentation** |
| **مصرف CPU و رم** | فضای کرنل (Zero Copy) | **فضای کرنل (سبک‌ترین پردازش هدر)** |
| **پشتیبانی از IP Spoofing** | دارد | **دارد (اسپوف جهت‌مند + `notrack`)** |

---

## 🔬 معماری و مقایسه هدر بسته‌ها

### ۱. بسته GRE over FOU (حاوی هدر GRE):
```text
┌──────────────┬──────────────┬───────────────────┬───────────────────┐
│ Outer IPv4   │  Outer UDP   │    GRE Header     │    Inner IPv4     │
│  (20 Bytes)  │  (8 Bytes)   │ (4-8 Bytes ثابت!) │ (دیتای اصلی کاربر)│
└──────────────┴──────────────┴───────────────────┴───────────────────┘
```

### ۲. بسته IPIP over FOU (حذف کامل امضای GRE):
```text
┌──────────────┬──────────────┬───────────────────────────────────────┐
│ Outer IPv4   │  Outer UDP   │              Inner IPv4               │
│  (20 Bytes)  │  (8 Bytes)   │          (دیتای اصلی کاربر)           │
└──────────────┴──────────────┴───────────────────────────────────────┘
                               ▲
      [پیلود UDP مستقیماً با ورژن IP (بایت 0x45) شروع می‌شود و هیچ هدر تانلی ندارد]
```

---

## ⚡ بهینه‌سازی‌ها و ویژگی‌های پایداری نسخه `v2.4.0`

* **صف‌بندی چندصفی بدون قفل (`mq` + `fq` و `noqueue`):**
  * روی کارت شبکه WAN دارای چندین صف TX از `mq` به همراه `fq` مجزا برای هر صف (`limit 10000-20000`، `buckets 1024-4096`، `flow_limit 1000`) استفاده می‌شود تا گلوگاه تک‌قفل (`horizon_drops` و `requeues`) حذف گردد.
  * روی اینترفیس مجازی تونل (`ipip*`) از `noqueue` بدون قفل استفاده می‌شود تا دوباره‌صف‌بندی حذف شود.
* **RSS چهار-تایی سخت‌افزاری + پاک‌سازی هوشمند RPS:**
  * در کارت‌های چندصفی (`RX_QUEUES > 1`) هش سخت‌افزاری `rx-flow-hash udp4 sdfn` فعال می‌شود.
  * RPS/RFS تنها زمانی که `RX_QUEUES < CORES` است فعال می‌گردد؛ در سرورهایی که `RX_QUEUES >= CORES` دارند، مقادیر `rps_cpus` و `rps_flow_cnt` به `0` پاک‌سازی می‌شوند تا طوفان IPI بین هسته‌ها و مصرف بالای `ksoftirqd` از بین برود.
* **اسپوفینگ جهت‌مند (`DO_IN_SPOOF` / `DO_OUT_SPOOF`) و اولویت تطبیق سریع در `nftables` (`fw_ipip_${ID}`):**
  * تنها جهتی که IP اسپوف متفاوت از IP واقعی دارد بازنویسی می‌شود و در سمت مقابل از بازنویسی بی‌مورد و محاسبه مجدد Checksum جلوگیری می‌گردد.
  * فیلتر `udp dport ${FOU_PORT}` در ابتدای رول قرار می‌گیرد و `notrack` در هر دو هوک **`prerouting -300`** و **`output -300`** اعمال می‌شود تا `nf_conntrack` پر نشود.
  * کلمپینگ مشروط MSS روی هر سه هوک **`fwd_mss` (`forward -150`)**، **`out_mss` (`output -150`)** و **`in_mss` (`input -150`)** برای پوشش کامل ترافیک فورواردی و سرویس‌های محلی (HAProxy/Xray/Nginx).
* **فعال‌سازی `encap-csum` و پورت‌های غیرتراتل:** انتخاب هوشمند پورت‌های استاندارد (`4500, 8443, 1194, ...`) همراه با اعتبارسنجی `ss -Hulnp` و `ip fou show` (از جمله `gue`).
* **بهینه‌سازی سخت‌افزار-محور کرنل (۴ سطح RAM + مقیاس CPU):** تنظیم هوشمند بافرهای TCP/UDP، `netdev_budget`، `dev_weight`، `ip_local_port_range = 20000 65535`، `tcp_base_mss = 1024`، `tcp_frto = 2` و `nf_conntrack_max` در `/etc/sysctl.d/99-xmanager-tunnel.conf` به همراه ثبت `hashsize` در `/etc/modprobe.d/99-xmanager-conntrack.conf` و ماژول‌ها در `/etc/modules-load.d/99-xmanager-ipip.conf`.
* **واچ‌داگ دو‌لایه کامل + قفل `flock`:** پایش خودکار جدول `fw_ipip_${ID}`، لیسنر کرنل `ip fou show` (`ipproto 4`)، وضعیت `UP` و آدرس IPv4 اینترفیس و سیستم Backoff تصاعدی (`60s → 120s → 300s`).

---

## 🛡 نحوه کارکرد تکنیک IP Spoofing در NFTables

در این متد، بسته‌ها پیش از خروج بازنویسی می‌شوند تا هویت واقعی سرورها از تحلیل‌گرهای مسیر اینترنت مخفی بماند:

```mermaid
sequenceDiagram
    autonumber
    participant IR as سرور ایران (Real: 109.122.251.102)
    participant DPI as فایروال / مسیر اینترنت
    participant KH as سرور خارج (Real: 85.121.183.101)

    Note over IR: ارسال پکت تونل IPIP روی پورت FOU (مثلاً 4500)
    IR->>IR: NFTables Output -300: اعمال notrack پیش از conntrack
    IR->>IR: NFTables Postrouting 300: تغییر سورس (در صورت فعال بودن Local Spoof)
    IR->>DPI: بسته UDP (سورس جعلی -> مقصد خارج)
    DPI->>KH: بسته به سرور خارج تحویل داده می‌شود
    KH->>KH: NFTables Prerouting -300: بازگردانی سورس به Real IP + notrack
    Note over KH: پکت به اینترفیس ipip6 تحویل و پردازش می‌شود
```

> [!IMPORTANT]
> برای کارکرد بدون قطعی اسپوف، قابلیت **uRPF** (`rp_filter`) باید خاموش (`0`) باشد. اسکریپت `ipip-fou.sh` این تنظیم را روی `all`، `default`، کارت WAN (با پشتیبانی از زیررابط‌های VLAN) و اینترفیس تونل به‌صورت خودکار اعمال می‌کند.

---

## ⚙️ پیش‌نیازها، پورت‌ها و استاندارد ساب‌نت

* **ساب‌نت استاندارد پروژه برای IPIP-FOU:** `10.81.${TUNNEL_ID}.0/30`
  * آی‌پی سرور ایران: `10.81.${TUNNEL_ID}.1/30`
  * آی‌پی سرور خارج: `10.81.${TUNNEL_ID}.2/30`
  * نام اینترفیس و جدول فایروال: `ipip${TUNNEL_ID}` و `fw_ipip_${TUNNEL_ID}`
* **ماژول‌های کرنل:** `ipip`، `tunnel4`، `fou`، `tcp_bbr`، `nf_conntrack`
* **محدوده MTU قابل تنظیم:** `1280` تا `1472` (پیش‌فرض پیشنهادی: `1400` با `MSS = 1360`)
* **تست‌های واحد (Unit Tests):** اسکریپت [`test_ipip_fou.sh`](./Tunnels/IPIP-FOU/test_ipip_fou.sh) برای اعتبارسنجی آفلاین منطق پورت، ساب‌نت، تولید اسکریپت، اسپوف جهت‌مند و واچ‌داگ (با اجرای `bash ./Tunnels/IPIP-FOU/test_ipip_fou.sh`).

---

## 🚀 آموزش گام‌به‌گام راه‌اندازی با اسکریپت

فایل اسکریپت در مسیر [`Tunnels/IPIP-FOU/ipip-fou.sh`](./Tunnels/IPIP-FOU/ipip-fou.sh) قرار دارد. روی هر دو سرور (ایران و خارج) اجرا کنید:

```bash
cd Tunnels/IPIP-FOU
chmod +x ipip-fou.sh
sudo ./ipip-fou.sh
```

### ۱. مراحل راه‌اندازی در سرور ایران (`3) Setup Iran Server`):
1. شناسه `Tunnel ID` (بین `1` تا `255`) و اینترفیس WAN را تایید کنید.
2. `Local Real IP` و `Remote Real IP` را وارد نمایید.
3. ساب‌نت پیشنهادی (`10.81.${ID}.0/30`) و در صورت نیاز `Local Spoof IP` / `Remote Spoof IP` را وارد کنید (با زدن Enter اسپوف خاموش و `notrack` فعال می‌شود).
4. مقدار `Tunnel MTU` (پیش‌فرض `1400`) و `FOU UDP Port` (پیشنهاد خودکار مانند `4500`) را تایید کنید.

### ۲. مراحل راه‌اندازی در سرور خارج (`4) Setup Kharej Server`):
1. دقیقاً همان `Tunnel ID`، `Tunnel Subnet`، `Tunnel MTU` و `FOU UDP Port` را وارد کنید.
2. در صورت استفاده از اسپوفینگ، مقادیر `Local Spoof` و `Remote Spoof` را **برعکس (Swapped)** سمت ایران وارد نمایید.

---

## 🔄 بهینه‌سازی و ارتقای یکپارچه تونل‌های قدیمی (گزینه ۱۹)

برای ارتقای تونل‌های قدیمی به `v2.4.0` یا اعمال بهینه‌سازی‌های زنده روی تونل‌های در حال کار:

1. اسکریپت [`ipip-fou.sh`](./Tunnels/IPIP-FOU/ipip-fou.sh) را روی **هر دو سرور ایران و خارج** اجرا کنید.
2. گزینه **`19) Optimize Existing Tunnels & Kernel`** را انتخاب کنید.
3. اسکریپت به‌صورت خودکار:
   * از فایل‌های فعلی در `/usr/local/bin/.ipip-backup-<timestamp>/` بکاپ می‌گیرد.
   * اسکریپت‌های `up` / `down` / `watchdog` و یونیت‌های systemd (همراه با وابستگی `nftables.service` و واچ‌داگ دو‌لایه) را بازتولید می‌کند.
   * تنظیمات زنده `mq+fq` / `noqueue`، `rx-flow-hash udp4 sdfn`، پاک‌سازی RPS اضافه، `advmss`، جدول اتمیک `nftables` (شامل بازیابی جدول حذف‌شده، اسپوف جهت‌مند و `in_mss`)، پاک‌سازی `conntrack` پورت FOU و `sysctl` متناسب با RAM/CPU سرور را **بدون قطعی** اعمال می‌نماید.
   * تنها برای تونل‌هایی که فاقد `encap-csum` هستند پیشنهاد ری‌استارت می‌دهد.

---

## 🔀 اتصال تونل به سیستم فورواردینگ

پس از برقراری تونل با `Tunnel ID = 6`، اینترفیس `ipip6` ساخته می‌شود و سرور خارج با آی‌پی `10.81.6.2` در دسترس است:

### فوروارد پورت با NFTables (روی سرور ایران):
```nftables
# Exclude FOU UDP port and SSH (22) from client DNAT rules
iifname "ens33" tcp dport { 443, 2083, 8443 } dnat to 10.81.6.2
iifname "ens33" udp dport { 443, 2083, 8443 } dnat to 10.81.6.2
oifname "ipip6" masquerade
```

### اتصال با HAProxy / Nginx Stream:
```nginx
stream {
    upstream backend_nodes {
        server 10.81.6.2:443;
    }
    server {
        listen 443;
        proxy_pass backend_nodes;
    }
}
```

---

## 🔄 سیستم پایش و سلامت خودکار (Keep-Alive & Watchdog)

* **سرویس اصلی (`ipip-tunnel-[ID].service`):** با `After=network-online.target nftables.service` اجرا می‌شود تا پس از ریبوت قوانین فایروال آن پاک نشوند.
* **سرویس Keep-Alive (`ipip-keepalive-[ID].service`):** با دستور `ping -c 12 -i 5 -W 2` هر ۵ ثانیه پکت زنده ارسال می‌کند تا سشن NAT فایروال‌های میانی منقضی نشود.
* **تایمر Watchdog (`ipip-watchdog-[ID].timer`):** با قفل `flock` در مسیر `/run/xmanager-ipip/` و ساختار دو‌لایه:
  * **لایه ۱ (فوری):** بررسی فعال بودن سرویس، وجود و `UP` بودن اینترفیس، وجود IPv4، ثبت بودن پورت در `ip fou show` (`ipproto 4`) و وجود جدول `fw_ipip_[ID]` (با کنترل Anti-Spam).
  * **لایه ۲ (هوشمند):** پینگ انتهای تونل و ری‌استارت پس از ۳ خطای متوالی با زمان‌سنج تصاعدی (**Cooldown: 60s → 120s → 300s**).

---

## 🛠 دستورات عیب‌یابی و خطایابی شبکه

```bash
# 1. Inspect IPIP-FOU interface, MTU, encap-csum, and remote endpoint
ip -d link show ipip6

# 2. Verify FOU UDP listener in Linux kernel (must show ipproto 4)
ip fou show

# 3. Verify atomic nftables ruleset (notrack, directional spoof, fwd_mss/out_mss/in_mss)
nft list table ip fw_ipip_6

# 4. Verify WAN multi-queue FQ (mq + fq) and lockless tunnel qdisc (noqueue)
tc -s qdisc show dev eth0
tc -s qdisc show dev ipip6

# 5. Verify WAN offloads (tso/gso/gro on, udp_tnl_segmentation off) & 4-tuple UDP RSS
ethtool -k eth0 | grep -E 'tcp-segmentation|generic-segmentation|generic-receive|udp_tnl'
ethtool -n eth0 rx-flow-hash udp4 2>/dev/null || true

# 6. Confirm outer FOU UDP traffic bypasses conntrack (should return 0 entries during traffic)
conntrack -L -p udp --dport 4500 2>/dev/null | wc -l

# 7. View tunnel service and watchdog logs
journalctl -u ipip-tunnel-6 -n 30 --no-pager
journalctl -t wd-ipip6 -n 30 --no-pager
```

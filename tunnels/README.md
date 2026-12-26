# XForwarder Standalone Tunnels Suite (`tunnels/`)

این پوشه شامل اسکریپت‌های کامل و مستقل تونل‌های کرنلی و TCP-over-TUN است که **هم به صورت مستقل از طریق CLI** (بدون نیاز به پنل) و **هم به صورت خودکار و یکپارچه از طریق داشبورد XForwarder** قابل نصب، شناسایی و مدیریت هستند.

---

## تونل‌های موجود

| پوشه | پروتکل | اینترفیس | ساب‌نت پیش‌فرض | کاربرد پیشنهادی |
| :--- | :--- | :--- | :--- | :--- |
| [`ESP-Direct`](./ESP-Direct/README.md) | IPsec ESP (XFRM + IKEv2 PSK) | `esp<ID>` | `10.87.<ID>.0/30` | مسیرهای نیازمند رمزنگاری استاندارد و Direct-Return (`nftables_dsr_synack` / `nftables_dsr_direct`) |
| [`GRE-FOU`](./GRE-FOU/README.md) | GRE over Foo-over-UDP | `gre<ID>` | `10.80.<ID>.0/30` | سازگاری بالا و پشتیبانی از GRE Key و اسپوفینگ اختیاری |
| [`IPIP-FOU`](./IPIP-FOU/README.md) | IPIP over Foo-over-UDP | `ipip<ID>` | `10.81.<ID>.0/30` | سبک‌ترین کپسوله‌سازی UDP با کمترین سربار (۲۸ بایت) و بدون امضای GRE |
| [`TCP-TUN`](./TCP-TUN/README.md) | L3 TUN over Multi-Stream TCP | `tcptun<ID>` | `10.88.<ID>.0/30` | دور زدن محدودیت، پکت‌لاست یا اختلال UDP و ESP با بستر TCP چندجریانی |
| [`BACKHAUL`](./BACKHAUL/README.md) | Backhaul Go Core (TUN/IPX, TUN/TCP, TCP) | `bh<ID>` | `10.90.<ID>.0/30` | تونل TUN روی IPX (UDP/TCP/ICMP/IPIP/GRE/BIP با Spoof) یا TCP اصالت‌سنجی‌شده |
| [`NONE-TUN`](./NONE-TUN/README.md) | Raw IPX + TPACKET_V3 + Symmetric Spoof | `nonet<ID>` | `10.93.<ID>.0/30` | تونل خام Go IPX با سربار صفر (TCP/UDP/ICMP)، اسنیف TPACKET_V3 و اسپوف دوطرفه |
| [`XHTTP-SPLIT`](./XHTTP-SPLIT/README.md) | Native L7 Split-Upload H2 mTLS Relay | `xhttp<ID>` | `10.91.<ID>.0/30` | رله تفکیک آپلود/دانلود برای `VLESS/XHTTP` بدون نیاز به IP Spoof در سرور خارج |

---

## اجرای مستقل (CLI بدون نیاز به پنل)

روی سرور لینوکس (`Ubuntu 22.04/24.04` یا `Debian 11/12` با دسترسی `root`) هر اسکریپت را مستقیماً اجرا کنید تا منوی تعاملی باز شود:

```bash
# ESP-Direct
sudo bash tunnels/ESP-Direct/esp-tunnel.sh

# GRE-FOU
sudo bash tunnels/GRE-FOU/fou.sh

# IPIP-FOU
sudo bash tunnels/IPIP-FOU/ipip-fou.sh

# TCP-TUN
sudo bash tunnels/TCP-TUN/tcptun.sh

# BACKHAUL (TCP / TUN-IPX / TUN-TCP)
sudo bash tunnels/BACKHAUL/backhaul.sh

# NONE-TUN (Raw IPX + TPACKET_V3 + Symmetric Spoof)
sudo bash tunnels/NONE-TUN/nonetun.sh
```

> هر تونلی که با این اسکریپت‌ها (حتی پیش از نصب XForwarder) راه‌اندازی شده باشد، توسط بخش **Nodes & Tunnels** در پنل XForwarder به‌صورت خودکار شناسایی (`Discovered`) و قابل تست و اتصال به قوانین فورواردینگ خواهد بود.

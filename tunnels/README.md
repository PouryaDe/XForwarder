# XForwarder Standalone Tunnels Suite (`tunnels/`)

این پوشه شامل اسکریپت‌های کامل و مستقل تونل‌های کرنلی و TCP-over-TUN است که **هم به صورت مستقل از طریق CLI** (بدون نیاز به پنل) و **هم به صورت خودکار و یکپارچه از طریق داشبورد XForwarder** قابل نصب، شناسایی و مدیریت هستند.

---

## تونل‌های موجود

| پوشه | پروتکل | اینترفیس | ساب‌نت پیش‌فرض | کاربرد پیشنهادی |
| :--- | :--- | :--- | :--- | :--- |
| [`ESP-Direct`](./ESP-Direct/README.md) | IPsec ESP (XFRM + IKEv2 PSK) | `esp<ID>` | `10.87.<ID>.0/30` | مسیرهای نیازمند رمزنگاری استاندارد و Direct-Return (`nftables_dsr_synack` / `nftables_dsr_direct`) |
| [`GRE-FOU`](./GRE-FOU/README.md) | GRE over FOU (`UDP`) **و GRE خام (`--carrier direct`, Proto 47)** | `gre<ID>` | `10.80.<ID>.0/30` | سازگاری بالا، GRE Key و اسپوف؛ حالت `direct` (MTU 1400) بهترین کارایی روی مسیرهای دارای اختلال TCP/UDP/ESP (`106–157 Mbps`) |
| [`IPIP-FOU`](./IPIP-FOU/README.md) | IPIP over Foo-over-UDP | `ipip<ID>` | `10.81.<ID>.0/30` | سبک‌ترین کپسوله‌سازی UDP با کمترین سربار (۲۸ بایت) و بدون امضای GRE |
| [`TCP-TUN`](./TCP-TUN/README.md) | L3 TUN over Multi-Stream TCP | `tcptun<ID>` | `10.88.<ID>.0/30` | دور زدن محدودیت، پکت‌لاست یا اختلال UDP و ESP با بستر TCP چندجریانی |
| [`BACKHAUL`](./BACKHAUL/README.md) | Backhaul Go Core (TUN/IPX, TUN/TCP, TCP) | `bh<ID>` | `10.90.<ID>.0/30` | تونل TUN روی IPX (UDP/TCP/ICMP/IPIP/GRE/BIP با Spoof) یا TCP اصالت‌سنجی‌شده |
| [`NONE-TUN`](./NONE-TUN/README.md) | Raw IPX + TPACKET_V3 + Symmetric Spoof | `nonet<ID>` | `10.93.<ID>.0/30` | تونل خام Go IPX با سربار صفر (TCP/UDP/ICMP)، اسنیف TPACKET_V3 و اسپوف دوطرفه |
| [`DAGGER-DCPI`](./DAGGER-DCPI/README.md) | DaggerCore 5.2 DCPI / IPX (`DX` + `AES-256-GCM` + XOR Mask) | `dcvip<ID>` | `10.94.<ID>.0/30` | تونل کم‌مصرف L3 (`~15MB RAM`) روی `ICMP`/`GRE`/`Proto58`/`IPIP` (دانلود باینری لینوکس در زمان نصب؛ مستقل از `BACKHAUL`/`NONE-TUN`) |
| [`XHTTP-SPLIT`](./XHTTP-SPLIT/README.md) | Native L7 Split-Upload H2 mTLS Relay | `xhttp<ID>` | `10.91.<ID>.0/30` | رله تفکیک آپلود/دانلود برای `VLESS/XHTTP` بدون نیاز به IP Spoof در سرور خارج |

---

## اجرای مستقل (CLI بدون نیاز به پنل)

روی سرور لینوکس (`Ubuntu 22.04/24.04` یا `Debian 11/12` با دسترسی `root`) هر اسکریپت را مستقیماً اجرا کنید تا منوی تعاملی باز شود:

```bash
# ESP-Direct
sudo bash tunnels/ESP-Direct/esp-tunnel.sh

# GRE-FOU (حالت UDP پیش‌فرض یا GRE خام Proto 47 با --carrier direct)
sudo bash tunnels/GRE-FOU/fou.sh
# مثال سریع GRE خام (پروتکل ۴۷، بدون سربار UDP، MTU 1400):
sudo bash tunnels/GRE-FOU/fou.sh --non-interactive --action install --carrier direct --id 1 --role iran --local-ip <IR_IP> --remote-ip <KH_IP> --mtu 1400 --key 1

# DaggerCore 5.2 DCPI / IPX (دانلود باینری لینوکس amd64/arm64 در زمان نصب)
sudo bash tunnels/DAGGER-DCPI/dagger-dcpi.sh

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

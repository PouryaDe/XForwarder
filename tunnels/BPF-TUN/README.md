# BPF-TUN (`tc eBPF` Kernel Stateless Anti-DPI Tunnel)

`BPF-TUN` یک تونل لایه ۳ (`10.92.<ID>.0/30`) کاملاً کرنلی بر پایه **`tc eBPF`** است که بدون کپی پکت به فضای کاربری، هدر بیرونی را در کرنل می‌چسباند و هم‌زمان تا ۱۲۸ بایت اول پکت داخلی را با کلید جریانی یکتا درجا (بدون حتی ۱ بایت افزایش سایز پکت) ماسک می‌کند تا هدر `0x45` IPv4 توسط DPI قابل شناسایی نباشد.

## ۳ حامل قابل انتخاب (Carriers)

| حامل | پروتکل روی سیم | سربار | مصرف CPU | کاربرد اصلی |
| :--- | :--- | :---: | :---: | :--- |
| **`esp-slim`** (پیش‌فرض) | IP Protocol 50 (`ESP`) | **`28 B`** | نزدیک صفر | جایگزین کم‌سربار `ESP-Direct` (نصف سربار و بدون رمزنگاری مضاعف) |
| **`quic-udp`** | UDP چندپورتی با هدر `QUIC 1-RTT` | **`33 B`** | بسیار کم + RSS | جایگزین ضد-DPI برای `IPIP-FOU` با پورت چرخشی متقارن برای هر جریان |
| **`fake-tcp`** | TCP استیت‌لس + هدر `TLS 1.3 AppData` | **`45 B`** | بسیار کم | جایگزین کرنلی `TCP-TUN` در مسیرهایی که UDP و ESP را مسدود/تراتل می‌کنند |

## نصب غیرتعاملی (CLI)

```bash
sudo bash bpftun.sh --non-interactive --action install \
  --id 1 --role iran --local-ip <IRAN_IP> --remote-ip <KHAREJ_IP> \
  --carrier esp-slim --psk <SHARED_PSK>
```

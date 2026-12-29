// Iran DSR & BGP Reference Dataset
// Add new verified ASNs, prefixes, or tested IPs here to extend the local tool.

window.DSR_DATA = {
  updatedAt: "2026-12-29",

  // Prefix-level overrides (used when an ASN has mixed per-prefix behavior, e.g. AS213953)
  knownPrefixes: {
    "88.218.16.0/24": {
      asn: "213953",
      status: "PASS",
      note: "Prefix 88.218.16.0/24 (AS213953) passed live DSR testing (3/3, 83.46 ms)."
    },
    "185.42.214.0/24": {
      asn: "213953",
      status: "FAIL",
      note: "Prefix 185.42.214.0/24 (AS213953) dropped at border in live testing (0/3)."
    },
    "2.145.0.0/16": {
      asn: "44244",
      status: "PASS",
      note: "Irancell Colo-Reserved (2.145.0.0/16): all 29/29 announced prefixes in AS44244 passed DSR scan."
    },
    "2.144.16.0/20": {
      asn: "44244",
      status: "FAIL",
      note: "Irancell (AS44244) non-colo block dropped at border (0/2 & 0/3)."
    },
    "79.175.180.0/24": {
      asn: "25184",
      status: "PASS",
      note: "Prefix 79.175.180.0/24 (AS25184 Afranet) passed full AS25184 scan (2/2)."
    },
    "79.175.189.0/24": {
      asn: "25184",
      status: "PASS",
      note: "Prefix 79.175.189.0/24 (AS25184 Afranet / NoAvaran-Fanavazeh) passed live DSR testing (3/3 & 2/2, 80.73 ms)."
    },
    "31.14.112.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 31.14.112.0/20 failed 0/2."
    },
    "31.47.32.0/19": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 32 /24 prefixes in 31.47.32.0/19 failed 0/2."
    },
    "46.102.128.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 46.102.128.0/20 failed 0/2."
    },
    "78.109.192.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 78.109.192.0/20 failed 0/2."
    },
    "79.175.128.0/18": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): 62/64 /24 prefixes in 79.175.128.0/18 failed 0/2 (only .180.0/24 and .189.0/24 passed)."
    },
    "80.75.0.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 80.75.0.0/20 failed 0/2."
    },
    "81.90.144.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 81.90.144.0/20 failed 0/2."
    },
    "86.104.32.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 86.104.32.0/20 failed 0/2."
    },
    "93.113.224.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 93.113.224.0/20 failed 0/2."
    },
    "185.3.125.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): 185.3.125.0/24 failed 0/2."
    },
    "185.3.126.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): 185.3.126.0/24 failed 0/2."
    },
    "185.3.127.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): 185.3.127.0/24 failed 0/2."
    },
    "217.11.16.0/20": {
      asn: "25184",
      status: "FAIL",
      note: "Full AS25184 scan (227 /24s): all 16 /24 prefixes in 217.11.16.0/20 failed 0/2."
    },
    "79.175.129.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 79.175.129.0/24 (AS25184 Afranet) dropped at border in live testing (0/3)."
    },
    "78.109.199.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 78.109.199.0/24 (AS25184 Afranet) dropped at border in live & mobile testing (0/3)."
    },
    "79.175.133.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 79.175.133.0/24 (AS25184 Afranet) dropped at border (0/3 on .69 and .95)."
    },
    "79.175.134.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 79.175.134.0/24 (AS25184 Afranet) dropped at border (0/3)."
    },
    "79.175.167.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 79.175.167.0/24 (AS25184 Afranet) dropped at border (0/3 on .10 and .11)."
    },
    "31.14.123.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 31.14.123.0/24 (AS25184 Afranet) dropped at border (0/3)."
    },
    "31.14.116.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 31.14.116.0/24 (AS25184 Afranet) dropped at border (0/3)."
    },
    "31.47.51.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 31.47.51.0/24 (AS25184 Afranet) dropped at border (0/3)."
    },
    "62.60.188.0/24": {
      asn: "215633",
      status: "PASS",
      note: "Prefix 62.60.188.0/24 (AbrBaranIDC, IRR AS215633) passed DSR (2/2 on 62.60.188.39)."
    },
    "62.60.223.0/24": {
      asn: "201949",
      status: "PASS",
      note: "Prefix 62.60.223.0/24 (Nahor-1, IRR AS201949) passed DSR (2/2 on 62.60.223.159)."
    },
    "94.184.11.0/24": {
      asn: "60631",
      status: "PASS",
      note: "Prefix 94.184.11.0/24 (AS60631 ParsPack) passed DSR (2/2 on 94.184.11.148)."
    },
    "85.133.202.0/24": {
      asn: "214922",
      status: "PASS",
      note: "Prefix 85.133.202.0/24 (AS214922 FanAvaran_Mihan_Mizban) passed DSR (2/2 on 85.133.202.207)."
    },
    "87.107.81.0/24": {
      asn: "214922",
      status: "FAIL",
      note: "Prefix 87.107.81.0/24 (AS214922 RESPINA) dropped at border (0/2)."
    },
    "81.12.54.0/24": {
      asn: "214922",
      status: "FAIL",
      note: "Prefix 81.12.54.0/24 (AS214922 RESPINA) dropped at border (0/2)."
    },
    "77.237.90.0/24": {
      asn: "214922",
      status: "FAIL",
      note: "Prefix 77.237.90.0/24 (AS214922 Broadband Users IP Pool) dropped at border (0/2 on .178, .179, .208)."
    },
    "87.107.83.0/24": {
      asn: "214922",
      status: "FAIL",
      note: "Prefix 87.107.83.0/24 (AS214922 Manageit_Cloud) dropped at border (0/2)."
    },
    "185.14.160.0/24": {
      asn: "214922",
      status: "FAIL",
      note: "Prefix 185.14.160.0/24 (AS214922 AE-ALNAFETHACOMPUTERSREQU) dropped at border (0/2)."
    },
    "87.236.208.0/24": {
      asn: "214949",
      status: "FAIL",
      note: "Prefix 87.236.208.0/24 (AS214949 AriaWeb) dropped at border (0/2)."
    },
    "193.228.169.0/24": {
      asn: "213953",
      status: "PASS",
      note: "Prefix 193.228.169.0/24 (AS213953 SHAHKAR) passed DSR (2/2 on 193.228.169.148)."
    },
    "87.107.168.0/24": {
      asn: "214078",
      status: "PASS",
      note: "Prefix 87.107.168.0/24 (AS214078 Pingbaz-Network-LTD) passed DSR (2/2 on 87.107.168.101)."
    },
    "193.228.91.0/24": {
      asn: "213953",
      status: "FAIL",
      note: "Prefix 193.228.91.0/24 (AS213953 SHAHKAR) dropped at border (0/2 on 193.228.91.230)."
    },
    "78.109.195.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 78.109.195.0/24 (AS25184 Afranet) dropped at border (0/2)."
    },
    "93.113.238.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 93.113.238.0/24 (AS25184 MCI) dropped at border (0/2)."
    },
    "79.175.151.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 79.175.151.0/24 (AS25184 Afranet) dropped at border (0/2)."
    },
    "46.102.130.0/24": {
      asn: "25184",
      status: "FAIL",
      note: "Prefix 46.102.130.0/24 (AS25184 Afranet) dropped at border (0/2)."
    },
    "91.102.127.0/24": {
      asn: "213727",
      status: "PASS",
      note: "Prefix 91.102.127.0/24 (AS213727 IR-VARESH-20260414) passed DSR (2/2 on 91.102.127.10)."
    },
    "178.239.159.0/24": {
      asn: "213727",
      status: "PASS",
      note: "Prefix 178.239.159.0/24 (AS213727 ParsanNet) passed DSR (2/2 on 178.239.159.10)."
    },
    "178.239.144.0/24": {
      asn: "213727",
      status: "FAIL",
      note: "Prefix 178.239.144.0/24 (AS213727 VareshCloud) dropped at border (0/2 on 178.239.144.10)."
    },
    "178.239.156.0/24": {
      asn: "213727",
      status: "FAIL",
      note: "Prefix 178.239.156.0/24 (AS213727 ParsanNet) dropped at border (0/2 on 178.239.156.10)."
    },
    "185.26.34.0/24": {
      asn: "213727",
      status: "FAIL",
      note: "Prefix 185.26.34.0/24 (AS213727 ParsanNet) dropped at border (0/2 on 185.26.34.10)."
    },
    "185.26.35.0/24": {
      asn: "213727",
      status: "FAIL",
      note: "Prefix 185.26.35.0/24 (AS213727 ParsanNet) dropped at border (0/2 on 185.26.35.10)."
    },
    "37.152.174.0/24": {
      asn: "213727",
      status: "FAIL",
      note: "Prefix 37.152.174.0/24 (AS213727 RAHANET) dropped at border (0/2 on 37.152.174.10)."
    },
    "94.183.240.0/24": {
      asn: "214192",
      status: "FAIL",
      note: "Prefix 94.183.240.0/24 (AS214192 EspyrCloudNetwork) dropped at border (0/3 on 94.183.240.65)."
    },
    "85.133.203.0/24": {
      asn: "214192",
      status: "FAIL",
      note: "Prefix 85.133.203.0/24 (AS214192 EspyrCoudNetwork) dropped at border (0/3 on 85.133.203.10)."
    },
    "185.215.229.0/24": {
      asn: "214192",
      status: "FAIL",
      note: "Prefix 185.215.229.0/24 (AS214192 IR-TRLCO-20170802) dropped at border (0/3 on 185.215.229.193)."
    },
    "87.107.92.0/24": {
      asn: "198154",
      status: "FAIL",
      note: "Prefix 87.107.92.0/24 (AS198154 parsabr / ARAMNETWORK) dropped at border (0/3 on 87.107.92.42)."
    }
  },

  // Only ASNs with live DSR test results
  knownAsns: {
    "42337": {
      name: "RESPINA-AS",
      label: "Respina Networks",
      status: "PASS",
      upstreams: "AS12880 (90033), AS49666 (29737)",
      summary: "Live wire-verified. Respina direct prefixes and primary downstream customers pass DSR cleanly.",
      ips: ["109.122.248.85"]
    },
    "219466": {
      name: "MEHRANHOST-AS",
      label: "MehranHost",
      status: "PASS",
      upstreams: "AS42337 (807)",
      summary: "Single-homed upstream on Respina (AS42337). Both tested IPs passed 3/3.",
      ips: ["94.184.40.66", "94.184.40.207"]
    },
    "49556": {
      name: "WEBDADE-AS",
      label: "Webdade Paydar",
      status: "PASS",
      upstreams: "AS42337 (1220), AS205207 (274)",
      summary: "Primary BGP upstream is AS42337 (weight 1220). Passed DSR spoof test 3/3.",
      ips: ["185.27.45.27"]
    },
    "214567": {
      name: "BIA2HOST / MITRALHOST",
      label: "MitralHost",
      status: "PASS",
      upstreams: "AS211421 (891) · 109.122.251.0/24 Respina block",
      summary: "Active in XForwarder production with DSR Hybrid (~10 TB/day spoofed download).",
      ips: ["109.122.251.99", "109.122.251.100", "109.122.251.101", "109.122.251.102", "109.122.251.104", "109.122.251.108"]
    },
    "34412": {
      name: "SABA-HOST",
      label: "Saba Abr Mizban LLC",
      status: "PASS",
      upstreams: "AS43754 (840), AS34918 (767), AS60976 (678)",
      summary: "Passed DSR spoof test 3/3 without AS42337 upstream (via AS43754 / AS34918). ICMP ping blocked.",
      ips: ["193.37.37.97"]
    },
    "202468": {
      name: "ABRARVAN-AS",
      label: "Noyan Abr Arvan Co.",
      status: "PASS",
      upstreams: "AS41881 (1249), AS42337 (1167), AS47330 (720)",
      summary: "Passed DSR spoof test 3/3 (37.152.176.0/21). ICMP ping from Kharej blocked.",
      ips: ["37.152.178.150"]
    },
    "213953": {
      name: "MIZBANDADEH-AS",
      label: "MizbanDadehPardis",
      status: "MIXED",
      upstreams: "AS42337 (561), AS205207 (446), AS35661 (251)",
      summary: "Per-prefix behavior: 88.218.16.0/24 & 193.228.169.0/24 PASSED; 185.42.214.0/24 & 193.228.91.0/24 FAILED.",
      ips: ["88.218.16.162", "193.228.169.148", "185.42.214.52", "185.42.214.89", "193.228.91.230"]
    },
    "25184": {
      name: "AFRANET-AS",
      label: "Afranet",
      status: "MIXED",
      upstreams: "AS49666 (13845), AS42337 (1495), AS48011 (268)",
      summary: "Full 227x /24 scan complete: only 2/227 prefixes PASSED (79.175.180.0/24 and 79.175.189.0/24); all other 225 /24s FAILED 0/2.",
      ips: ["79.175.180.10", "79.175.189.52", "79.175.129.237", "79.175.133.95", "79.175.133.69", "79.175.134.221", "79.175.167.10", "79.175.167.11", "31.14.123.157", "31.14.116.46", "31.47.51.55", "78.109.199.233"]
    },
    "44244": {
      name: "IRANCELL-AS",
      label: "MTN Irancell",
      status: "MIXED",
      upstreams: "AS49666 (3521)",
      summary: "Full 563-prefix scan: only 2.145.0.0/16 (Colo-Reserved, 29/29 prefixes) PASSED; all other 534 prefixes (e.g. 2.144.0.0/16) FAILED 0/2.",
      ips: ["2.145.0.10", "2.145.16.10", "2.144.29.57"]
    },
    "214192": {
      name: "ESPYRCLOUD-AS",
      label: "EspyrCloudNetworks",
      status: "FAIL",
      upstreams: "AS42337 (281), AS198154 (780) · International Anti-Spoof active",
      summary: "Full 3/3 IPv4 prefix scan FAILED (0/3): 94.183.240.0/24, 85.133.203.0/24, and 185.215.229.0/24 all drop DSR at the border. Note: Half-Spoof GRE using src=194.225.152.x passes.",
      ips: ["185.215.229.193", "94.183.240.65", "85.133.203.10"]
    },
    "213807": {
      name: "TEHRANSERVER-AS",
      label: "TehranServer",
      status: "FAIL",
      upstreams: "—",
      summary: "Spoofed DSR test dropped (0/3).",
      ips: ["94.182.129.158"]
    },
    "60631": {
      name: "PARSPACK-AS",
      label: "ParsPack",
      status: "PASS",
      upstreams: "—",
      summary: "94.184.11.0/24 (ParsPack) passed DSR (2/2 on 94.184.11.148).",
      ips: ["94.184.11.148"]
    },
    "215633": {
      name: "ABRBARAN-IDC",
      label: "AbrBaranIDC",
      status: "PASS",
      upstreams: "IRR origin AS215633 (62.60.188.0/24)",
      summary: "62.60.188.0/24 passed DSR (2/2 on 62.60.188.39).",
      ips: ["62.60.188.39"]
    },
    "201949": {
      name: "NAHOR-1",
      label: "Nahor-1",
      status: "PASS",
      upstreams: "IRR origin AS201949 (62.60.223.0/24)",
      summary: "62.60.223.0/24 passed DSR (2/2 on 62.60.223.159).",
      ips: ["62.60.223.159"]
    },
    "214922": {
      name: "MANAGEIT-RESPINA-AS",
      label: "ManageIt / Respina Sub",
      status: "MIXED",
      upstreams: "Per-prefix routing",
      summary: "85.133.202.0/24 (FanAvaran_Mihan_Mizban) PASSES (2/2); 87.107.81/24, 81.12.54/24, 77.237.90/24, 87.107.83/24, 185.14.160/24 FAIL (0/2).",
      ips: ["85.133.202.207", "87.107.81.11", "81.12.54.68", "77.237.90.179", "87.107.83.158", "185.14.160.179"]
    },
    "214949": {
      name: "ARIAWEB-AS",
      label: "AriaWeb",
      status: "FAIL",
      upstreams: "—",
      summary: "87.236.208.0/24 dropped at border (0/2 on 87.236.208.70).",
      ips: ["87.236.208.70"]
    },
    "214078": {
      name: "PINGBAZ-AS",
      label: "Pingbaz Network LTD",
      status: "PASS",
      upstreams: "—",
      summary: "87.107.168.0/24 passed DSR (2/2 on 87.107.168.101).",
      ips: ["87.107.168.101"]
    },
    "213727": {
      name: "Varesh-ASN",
      label: "Varesh Cloud Hosting",
      status: "MIXED",
      upstreams: "AS34918 (780), AS204650 (274), AS42337 (264)",
      summary: "Full /24 scan (2/7 passed): 91.102.127.0/24 (IR-VARESH-20260414) & 178.239.159.0/24 (ParsanNet) PASS (2/2); 185.26.34-35/24, 178.239.144/24, 178.239.156/24, 37.152.174/24 FAIL (0/2).",
      ips: ["91.102.127.10", "178.239.159.10", "178.239.144.10", "178.239.156.10", "185.26.34.10", "185.26.35.10", "37.152.174.10"]
    },
    "198154": {
      name: "PARSABR-AS",
      label: "Pars Abr Toseeh Ertebatat",
      status: "FAIL",
      upstreams: "AS42337 (Respina) · AS49666 (TIC)",
      summary: "Tested prefix 87.107.92.0/24 (ARAMNETWORK) dropped at border (0/3 on 87.107.92.42). 25 other /24 prefixes in AS198154 untested.",
      ips: ["87.107.92.42"]
    }
  },

  transitAsns: {
    "49666": {
      name: "TIC-GW-AS",
      label: "Telecommunication Infrastructure Co.",
      status: "GATEWAY",
      upstreams: "AS12389 (18869), AS137409 (272), AS12297 (329)",
      summary: "Primary international border gateway for Iran where inbound uRPF / Anti-Spoof policies are enforced.",
      ips: []
    },
    "12880": {
      name: "DCI-AS",
      label: "Iran Information Technology Co.",
      status: "TRANSIT",
      upstreams: "AS49666 (116347)",
      summary: "Tier-1 domestic transit between TIC (AS49666) and downstream ISPs like Respina and AbreNik.",
      ips: []
    },
    "205207": {
      name: "ABRENIK-CLOUD",
      label: "AbreNik Cloud",
      status: "TRANSIT",
      upstreams: "AS24631 (3998), AS42337 (582), AS12880 (536), AS6736 (261)",
      summary: "Primary upstream is AS24631. Tested downstream 185.42.214.0/24 failed DSR (0/3).",
      ips: []
    }
  },

  testedIps: [
    { ip: "109.122.248.85", asn: "AS42337", holder: "Respina", upstream: "Direct AS42337", result: "PASS", note: "Live wire-verified (tcpdump)" },
    { ip: "109.122.251.99", asn: "AS214567", holder: "MitralHost", upstream: "109.122.251.0/24 (Respina)", result: "PASS", note: "Production active (~10 TB/day DSR)" },
    { ip: "109.122.251.100..108", asn: "AS214567", holder: "MitralHost", upstream: "109.122.251.0/24 (Respina)", result: "PASS", note: "Production active" },
    { ip: "94.184.40.66", asn: "AS219466", holder: "MehranHost", upstream: "AS42337 (807)", result: "PASS", note: "3/3 received · 78.05 ms · Ubuntu 24.04" },
    { ip: "94.184.40.207", asn: "AS219466", holder: "MehranHost", upstream: "AS42337 (807)", result: "PASS", note: "3/3 received · 93.02 ms · Ubuntu 24.04" },
    { ip: "185.27.45.27", asn: "AS49556", holder: "Webdade", upstream: "AS42337 (1220) + AS205207", result: "PASS", note: "3/3 received · 85.14 ms · Ubuntu 22.04" },
    { ip: "193.37.37.97", asn: "AS34412", holder: "Saba Abr Mizban", upstream: "AS43754 (840) · AS34918", result: "PASS", note: "3/3 received · ICMP blocked from Kharej" },
    { ip: "88.218.16.162", asn: "AS213953", holder: "MizbanDadeh", upstream: "AS42337 (561) + AS205207", result: "PASS", note: "3/3 received · 83.46 ms (88.218.16.0/24)" },
    { ip: "37.152.178.150", asn: "AS202468", holder: "AbrArvan", upstream: "AS41881 (1249) + AS42337 (1167)", result: "PASS", note: "3/3 received · ICMP blocked from Kharej" },
    { ip: "78.109.199.233", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · Mobile & server tests failed" },
    { ip: "78.109.194.109", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received" },
    { ip: "78.109.193.154", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received" },
    { ip: "31.47.42.205", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received" },
    { ip: "31.47.45.219", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received" },
    { ip: "81.90.147.155", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received" },
    { ip: "2.145.0.10", asn: "AS44244", holder: "Irancell (Colo)", upstream: "AS49666 (3521)", result: "PASS", note: "2.145.0.0/16 (Colo-Reserved): 29/29 announced prefixes passed" },
    { ip: "2.144.29.57", asn: "AS44244", holder: "Irancell", upstream: "AS49666 (3521)", result: "FAIL", note: "0/3 received · 100% ICMP loss from Kharej" },
    { ip: "185.42.214.52", asn: "AS213953", holder: "MizbanDadeh", upstream: "AS205207 / AS35661", result: "FAIL", note: "0/3 received · 81 ms (185.42.214.0/24)" },
    { ip: "185.42.214.89", asn: "AS213953", holder: "MizbanDadeh", upstream: "AS205207 / AS35661", result: "FAIL", note: "0/3 received · 82 ms (185.42.214.0/24)" },
    { ip: "185.215.229.193", asn: "AS214192", holder: "EspyrCloud", upstream: "International Anti-Spoof", result: "FAIL", note: "0/3 received (GRE Half-Spoof via 194.225.152.x works)" },
    { ip: "94.182.129.158", asn: "AS213807", holder: "TehranServer", upstream: "—", result: "FAIL", note: "0/3 received · 81.3 ms" },
    { ip: "79.175.180.10", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "PASS", note: "2/2 received in full 227-/24 scan (79.175.180.0/24)" },
    { ip: "79.175.189.52", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "PASS", note: "3/3 received · 80.73 ms (79.175.189.0/24)" },
    { ip: "79.175.129.237", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 91.9 ms (79.175.129.0/24)" },
    { ip: "79.175.133.95", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 77.55 ms (79.175.133.0/24)" },
    { ip: "79.175.133.69", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 76.99 ms (79.175.133.0/24)" },
    { ip: "79.175.134.221", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 88.42 ms (79.175.134.0/24)" },
    { ip: "79.175.167.10", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 77.17 ms (79.175.167.0/24)" },
    { ip: "79.175.167.11", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 88.74 ms (79.175.167.0/24)" },
    { ip: "31.14.123.157", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 77.59 ms (31.14.123.0/24)" },
    { ip: "31.14.116.46", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 86.19 ms (31.14.116.0/24)" },
    { ip: "31.47.51.55", asn: "AS25184", holder: "Afranet", upstream: "AS49666 (13845)", result: "FAIL", note: "0/3 received · 85.67 ms (31.47.51.0/24)" },
    { ip: "62.60.188.39", asn: "AS215633", holder: "AbrBaranIDC", upstream: "62.60.188.0/24", result: "PASS", note: "2/2 received (zero-backscatter scan)" },
    { ip: "62.60.223.159", asn: "AS201949", holder: "Nahor-1", upstream: "62.60.223.0/24", result: "PASS", note: "2/2 received (zero-backscatter scan)" },
    { ip: "94.184.11.148", asn: "AS60631", holder: "ParsPack", upstream: "94.184.11.0/24", result: "PASS", note: "2/2 received (zero-backscatter scan)" },
    { ip: "85.133.202.207", asn: "AS214922", holder: "FanAvaran_Mihan_Mizban", upstream: "85.133.202.0/24", result: "PASS", note: "2/2 received (zero-backscatter scan)" },
    { ip: "87.236.208.70", asn: "AS214949", holder: "AriaWeb", upstream: "87.236.208.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "87.107.81.11", asn: "AS214922", holder: "RESPINA", upstream: "87.107.81.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "81.12.54.68", asn: "AS214922", holder: "RESPINA", upstream: "81.12.54.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "77.237.90.179", asn: "AS214922", holder: "Respina Broadband", upstream: "77.237.90.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "77.237.90.208", asn: "AS214922", holder: "Respina Broadband", upstream: "77.237.90.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "77.237.90.178", asn: "AS214922", holder: "Respina Broadband", upstream: "77.237.90.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "87.107.83.158", asn: "AS214922", holder: "Manageit_Cloud", upstream: "87.107.83.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "185.14.160.179", asn: "AS214922", holder: "AlNafetha", upstream: "185.14.160.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "193.228.169.148", asn: "AS213953", holder: "SHAHKAR", upstream: "193.228.169.0/24", result: "PASS", note: "2/2 received (zero-backscatter scan)" },
    { ip: "87.107.168.101", asn: "AS214078", holder: "Pingbaz-Network-LTD", upstream: "87.107.168.0/24", result: "PASS", note: "2/2 received (zero-backscatter scan)" },
    { ip: "193.228.91.230", asn: "AS213953", holder: "SHAHKAR", upstream: "193.228.91.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "78.109.195.93", asn: "AS25184", holder: "Afranet", upstream: "78.109.195.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "93.113.238.50", asn: "AS25184", holder: "Afranet (MCI)", upstream: "93.113.238.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "31.47.51.88", asn: "AS25184", holder: "Afranet", upstream: "31.47.51.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "79.175.151.158", asn: "AS25184", holder: "Afranet", upstream: "79.175.151.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "46.102.130.68", asn: "AS25184", holder: "Afranet", upstream: "46.102.130.0/24", result: "FAIL", note: "0/2 received" },
    { ip: "91.102.127.10", asn: "AS213727", holder: "Varesh Cloud (IR-VARESH)", upstream: "91.102.127.0/24", result: "PASS", note: "2/2 received (full ASN scan)" },
    { ip: "178.239.159.10", asn: "AS213727", holder: "Varesh Cloud (ParsanNet)", upstream: "178.239.159.0/24", result: "PASS", note: "2/2 received (full ASN scan)" },
    { ip: "178.239.144.10", asn: "AS213727", holder: "Varesh Cloud", upstream: "178.239.144.0/24", result: "FAIL", note: "0/2 received (full ASN scan)" },
    { ip: "178.239.156.10", asn: "AS213727", holder: "Varesh Cloud (ParsanNet)", upstream: "178.239.156.0/24", result: "FAIL", note: "0/2 received (full ASN scan)" },
    { ip: "185.26.34.10", asn: "AS213727", holder: "Varesh Cloud (ParsanNet)", upstream: "185.26.34.0/24", result: "FAIL", note: "0/2 received (full ASN scan)" },
    { ip: "185.26.35.10", asn: "AS213727", holder: "Varesh Cloud (ParsanNet)", upstream: "185.26.35.0/24", result: "FAIL", note: "0/2 received (full ASN scan)" },
    { ip: "37.152.174.10", asn: "AS213727", holder: "Varesh Cloud (RAHANET)", upstream: "37.152.174.0/24", result: "FAIL", note: "0/2 received (full ASN scan)" },
    { ip: "94.183.240.65", asn: "AS214192", holder: "EspyrCloud (EspyrCloudNetwork)", upstream: "AS42337 -> AS205207 -> AS198154", result: "FAIL", note: "0/3 received · 90.80 ms avg ICMP (94.183.240.0/24)" },
    { ip: "85.133.203.10", asn: "AS214192", holder: "EspyrCloud (EspyrCoudNetwork)", upstream: "AS49666 -> AS12880 -> AS42337", result: "FAIL", note: "0/3 received (85.133.203.0/24 full ASN scan)" },
    { ip: "87.107.92.42", asn: "AS198154", holder: "Pars Abr (ARAMNETWORK)", upstream: "AS49666 -> AS42337 -> AS198154", result: "FAIL", note: "0/3 received · 84.85 ms avg ICMP (87.107.92.0/24)" }
  ]
};

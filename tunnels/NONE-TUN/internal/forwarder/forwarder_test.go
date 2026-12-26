package forwarder

import "testing"

func TestParseMappings(t *testing.T) {
	rules, err := ParseMappings([]string{
		"8080=10.93.1.2:8080",
		"443:tcp=10.93.1.2:8443",
		"127.0.0.1:2000-2002:udp=10.93.1.2:3000-3002",
		"9090=9091",
	}, "10.93.1.2")
	if err != nil {
		t.Fatalf("ParseMappings failed: %v", err)
	}
	if len(rules) != 4 {
		t.Fatalf("expected 4 rules, got %d", len(rules))
	}
	if rules[1].Proto != "tcp" || rules[1].ListenPortStart != 443 || rules[1].TargetPortStart != 8443 {
		t.Fatalf("unexpected rule[1]: %+v", rules[1])
	}
	if rules[2].ListenIP != "127.0.0.1" || rules[2].Proto != "udp" || rules[2].ListenPortEnd != 2002 {
		t.Fatalf("unexpected rule[2]: %+v", rules[2])
	}
	if rules[3].TargetIP != "10.93.1.2" || rules[3].TargetPortStart != 9091 {
		t.Fatalf("unexpected rule[3]: %+v", rules[3])
	}
}

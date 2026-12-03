package main

import (
	"bytes"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"time"
)

func main() {
	if len(os.Args) > 1 && os.Args[1] == "v5" {
		v5Main()
		return
	}
	fmt.Fprintln(os.Stderr, "usage: hgv5 v5 -vid <video id> [-tries 4]")
	fmt.Println(`{"ok":false,"error":"usage"}`)
}

func uuid() string {
	var r [16]byte
	rand.Read(r[:])
	r[6] = (r[6] & 0x0f) | 0x40
	r[8] = (r[8] & 0x3f) | 0x80
	return hex.EncodeToString(r[0:4]) + "-" + hex.EncodeToString(r[4:6]) + "-" + hex.EncodeToString(r[6:8]) + "-" + hex.EncodeToString(r[8:10]) + "-" + hex.EncodeToString(r[10:16])
}

func parseI(s string) uint32 {
	var v uint64
	for i := 0; i < len(s); i++ {
		v = v*10 + uint64(s[i]-'0')
	}
	return uint32(v)
}
func be32(v uint32) []byte { return []byte{byte(v >> 24), byte(v >> 16), byte(v >> 8), byte(v)} }
func le32(v uint32) []byte { return []byte{byte(v), byte(v >> 8), byte(v >> 16), byte(v >> 24)} }
func b64(b []byte) string  { return base64.StdEncoding.EncodeToString(b) }

func logf(format string, a ...any) { fmt.Fprintf(os.Stderr, format+"\n", a...) }

func randHex(n int) string { b := make([]byte, n); rand.Read(b); return hex.EncodeToString(b) }

var uaApp = "com.phoenix.read/73532 (Linux; U; Android 16; zh_CN; 25053RT47C; Build/BP2A.250605.031.A3; Cronet/TTNetVersion:04657795 2026-01-23 QuicVersion:c67e9834 2025-09-08)"

func baseQuery(ver string) url.Values {
	// 与上游 7.4.7.32 真实客户端一致的精简 query（多带参数会让签名口径对不上）。
	name := "7.4.5.32"
	if ver == "74732" {
		name = "7.4.7.32"
	} else if ver == "73532" {
		name = "7.3.5.32"
	}
	q := url.Values{}
	for k, v := range map[string]string{
		"aid": "8662", "app_name": "novelread",
		"version_code": ver, "version_name": name,
		"update_version_code": ver, "manifest_version_code": ver,
		"os": "android", "ssmix": "a", "channel": "update_64",
		"device_platform": "android", "device_type": "25053RT47C", "device_brand": "Redmi",
		"os_version": "16", "os_api": "36", "ac": "wifi", "language": "zh",
		"host_abi": "arm64-v8a",
	} {
		q.Set(k, v)
	}
	return q
}

func register() (string, string) {
	hdr := map[string]any{"display_name": "红果免费短剧", "aid": 8662, "app_version": "7.3.5.32", "version_code": 73532,
		"manifest_version_code": 73532, "update_version_code": 73532, "channel": "update_64", "package": "com.phoenix.read",
		"app_language": "zh", "os": "Android", "os_version": "16", "os_api": 36, "device_model": "25053RT47C",
		"device_brand": "Redmi", "device_manufacturer": "Xiaomi", "cpu_abi": "arm64-v8a", "density_dpi": 520,
		"display_density": "xxhdpi", "resolution": "2772x1280", "language": "zh", "timezone": 8, "access": "wifi",
		"openudid": randHex(8), "clientudid": uuid(), "cdid": uuid(), "region": "CN", "tz_name": "Asia/Shanghai",
		"tz_offset": 28800, "sim_region": "cn", "device_platform": "android", "not_request_sender": 0, "is_system_app": 0,
		"sdk_flavor": "china", "rom": "OS2.0", "rom_version": "BP2A.250605.031.A3"}
	body, _ := json.Marshal(map[string]any{"magic_tag": "ss_app_log", "header": hdr, "_gen_time": time.Now().UnixMilli()})
	q := baseQuery("73532")
	q.Set("req_id", uuid())
	q.Set("_rticket", fmt.Sprint(time.Now().UnixMilli()))
	req, _ := http.NewRequest("POST", "https://log.snssdk.com/service/2/device_register/?"+q.Encode(), bytes.NewReader(body))
	req.Header.Set("User-Agent", uaApp)
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Content-Type", "application/json; charset=utf-8")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		logf("register err %v", err)
		return "", ""
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	var out map[string]any
	json.Unmarshal(data, &out)
	n := len(data)
	if n > 200 {
		n = 200
	}
	logf("register status=%d len=%d %s", resp.StatusCode, len(data), string(data[:n]))
	d, _ := out["device_id_str"].(string)
	i, _ := out["install_id_str"].(string)
	return d, i
}

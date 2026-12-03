package main

// hgv5: 红果 v5 取流命令行。上游 2026-11 起播放接口要 v5 Medusa/Helios 签名，
// 并且对「同一个 iid+device_id 反复请求」静默返回 200+0，只有换新身份才给数据，
// 所以这里每次尝试都重新注册一个匿名设备。
//
// 用法：
//   hgv5 v5 -vid 7712886408943242264 [-tries 4]
// 输出（单行 JSON）：
//   {"ok":true,"device_id":"...","install_id":"...","body":{...player 原始响应...}}
//   {"ok":false,"status":200,"len":0}

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"time"
)

const (
	// 2026-12-03 上游口径：批量入口迁到 preload/v1（gzip 请求体 + field21=369 + 零 flags）。
	v5PlayerURL  = "https://api5-normal-sinfonlinea.fqnovel.com/novel/player/multi_video_model/player/v1/"
	v5PreloadURL = "https://api5-normal-sinfonlinea.fqnovel.com/novel/player/multi_video_model/preload/v1"
)

func v5Body(vid string) []byte {
	return []byte(`{"biz_param":{"detail_page_version":0,"device_level":4,"disable_digg_stat":false,"disable_video_relate_book":false,"need_all_video_definition":true,"need_mp4_align":false,"use_os_player":false,"use_server_dns":false,"video_platform":1024},"mixed_video_id_map":{"1004":["` + vid + `"]},"dr_scene":"preload"}`)
}

// v5Signed 只做签名不发送：返回完整 URL、请求头、payload。
func v5Signed(base, dev, iid, vid string) (string, map[string]string, []byte, error) {
	q := baseQuery("74732")
	q.Set("device_id", dev)
	q.Set("iid", iid)
	q.Set("cdid", uuid())
	raw := v5Body(vid)
	// 请求体先 gzip 再签名：上游校验的是压缩后的字节摘要。
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	if _, err := zw.Write(raw); err != nil {
		return "", nil, nil, err
	}
	if err := zw.Close(); err != nil {
		return "", nil, nil, err
	}
	payload := buf.Bytes()
	full, hdr, err := hongguoV5Sign(base, q, payload, time.Now())
	if err != nil {
		return "", nil, nil, err
	}
	headers := map[string]string{
		"User-Agent":       "okhttp/4.12.0",
		"Accept":           "application/json",
		"Content-Encoding": "gzip",
	}
	if u, err := url.Parse(full); err == nil {
		tk := u.Query().Get("_rticket")
		ts := tk
		if len(ts) > 10 {
			ts = ts[:10]
		}
		headers["x-ss-req-ticket"] = tk
		headers["x-tt-request-tag"] = "t=0;n=0"
		headers["passport-sdk-version"] = "50561"
		headers["sdk-version"] = "2"
		headers["x-xs-from-web"] = "0"
		headers["x-khronos"] = ts
		headers["x-ladon"] = b64(be32(parseI(ts)))
		headers["x-argus"] = b64(le32(parseI(ts)))
		headers["x-tt-dt"] = ""
	}
	for k, v := range hdr {
		headers[k] = v
	}
	return full, headers, payload, nil
}

// v5Fetch 用一套身份打一次播放接口，返回响应体与状态码。
func v5Fetch(base, dev, iid, vid string) ([]byte, int) {
	full, headers, payload, err := v5Signed(base, dev, iid, vid)
	if err != nil {
		return nil, -1
	}
	req, err := http.NewRequest("POST", full, bytes.NewReader(payload))
	if err != nil {
		return nil, -1
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	client := &http.Client{Timeout: 12 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return nil, -1
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	return data, resp.StatusCode
}

// v5Probe: 换身份重试，直到拿到非空正文。
func v5Resolve(vid string, tries int, dev, iid string) ([]byte, string, string) {
	if tries < 1 {
		tries = 1
	}
	for i := 0; i < tries; i++ {
		d, n := dev, iid
		if d == "" || n == "" {
			d, n = register()
		}
		if d == "" || n == "" {
			continue
		}
		data, status := v5Fetch(v5PlayerURL, d, n, vid)
		if status == 200 && len(data) > 0 {
			return data, d, n
		}
		dev, iid = "", "" // 复用身份失败就换新身份
	}
	return nil, "", ""
}

func v5Main() {
	fs := flag.NewFlagSet("v5", flag.ExitOnError)
	vid := fs.String("vid", "", "video id")
	tries := fs.Int("tries", 4, "attempts (new device each)")
	dev := fs.String("dev", "", "reuse this device_id")
	iid := fs.String("iid", "", "reuse this install_id")
	mint := fs.Bool("mint", false, "only register a fresh identity and print it")
	sign := fs.Bool("sign", false, "only sign: print url/headers/body, caller sends it")
	fs.Parse(os.Args[2:])
	if *mint {
		d, n := register()
		out, _ := json.Marshal(map[string]any{"ok": d != "" && n != "", "device_id": d, "install_id": n})
		fmt.Println(string(out))
		return
	}
	if *sign {
		d, n := *dev, *iid
		if d == "" || n == "" {
			d, n = register()
		}
		if d == "" || n == "" {
			fmt.Println(`{"ok":false,"error":"register_failed"}`)
			return
		}
		full, hdrs, payload, err := v5Signed(v5PlayerURL, d, n, *vid)
		if err != nil {
			out, _ := json.Marshal(map[string]any{"ok": false, "error": "sign_failed"})
			fmt.Println(string(out))
			return
		}
		out, _ := json.Marshal(map[string]any{
			"ok": true, "device_id": d, "install_id": n,
			"url": full, "headers": hdrs, "body": string(payload),
		})
		fmt.Println(string(out))
		return
	}
	if *vid == "" {
		fmt.Println(`{"ok":false,"error":"missing -vid"}`)
		os.Exit(2)
	}
	data, d, n := v5Resolve(*vid, *tries, *dev, *iid)
	if len(data) == 0 {
		out, _ := json.Marshal(map[string]any{"ok": false, "status": 200, "len": 0, "device_id": d, "install_id": n})
		fmt.Println(string(out))
		return
	}
	out, _ := json.Marshal(map[string]any{"ok": true, "device_id": d, "install_id": n, "body": json.RawMessage(data)})
	fmt.Println(string(out))
}

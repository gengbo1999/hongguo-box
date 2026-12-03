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
	v5PlayerURL  = "https://api5-normal-sinfonlinea.fqnovel.com/novel/player/multi_video_model/player/v1/"
	v5PreloadURL = "https://reading.snssdk.com/novel/player/multi_video_model/preload/v1"
)

func v5Body(vid string) []byte {
	return []byte(`{"biz_param":{"detail_page_version":0,"device_level":4,"disable_digg_stat":false,"disable_video_relate_book":false,"need_all_video_definition":true,"need_mp4_align":false,"use_os_player":false,"use_server_dns":false,"video_platform":1024},"mixed_video_id_map":{"1004":["` + vid + `"]},"dr_scene":"preload"}`)
}

// v5Fetch 用一套新身份打一次播放接口，返回响应体与状态码。
func v5Fetch(base, dev, iid, vid string) ([]byte, int) {
	q := baseQuery("74532")
	q.Set("device_id", dev)
	q.Set("iid", iid)
	q.Set("cdid", uuid())
	payload := v5Body(vid)
	full, hdr, err := hongguoV5Sign(base, q, payload, time.Now())
	if err != nil {
		return nil, -1
	}
	req, _ := http.NewRequest("POST", full, bytes.NewReader(payload))
	req.Header.Set("User-Agent", uaApp)
	req.Header.Set("Accept", "application/json; charset=utf-8,application/x-protobuf")
	if u, err := url.Parse(full); err == nil {
		tk := u.Query().Get("_rticket")
		ts := tk
		if len(ts) > 10 {
			ts = ts[:10]
		}
		req.Header.Set("x-ss-req-ticket", tk)
		req.Header.Set("x-tt-request-tag", "t=0;n=0")
		req.Header.Set("passport-sdk-version", "50561")
		req.Header.Set("sdk-version", "2")
		req.Header.Set("x-xs-from-web", "0")
		req.Header.Set("x-khronos", ts)
		req.Header.Set("x-ladon", b64(be32(parseI(ts))))
		req.Header.Set("x-argus", b64(le32(parseI(ts))))
		req.Header.Set("x-tt-dt", "")
	}
	for k, v := range hdr {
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
func v5Resolve(vid string, tries int) ([]byte, string, string) {
	if tries < 1 {
		tries = 1
	}
	for i := 0; i < tries; i++ {
		dev, iid := register()
		if dev == "" || iid == "" {
			continue
		}
		data, status := v5Fetch(v5PlayerURL, dev, iid, vid)
		if status == 200 && len(data) > 0 {
			return data, dev, iid
		}
	}
	return nil, "", ""
}

func v5Main() {
	fs := flag.NewFlagSet("v5", flag.ExitOnError)
	vid := fs.String("vid", "", "video id")
	tries := fs.Int("tries", 4, "attempts (new device each)")
	fs.Parse(os.Args[2:])
	if *vid == "" {
		fmt.Println(`{"ok":false,"error":"missing -vid"}`)
		os.Exit(2)
	}
	data, dev, iid := v5Resolve(*vid, *tries)
	if len(data) == 0 {
		out, _ := json.Marshal(map[string]any{"ok": false, "status": 200, "len": 0})
		fmt.Println(string(out))
		return
	}
	out, _ := json.Marshal(map[string]any{"ok": true, "device_id": dev, "install_id": iid, "body": json.RawMessage(data)})
	fmt.Println(string(out))
}
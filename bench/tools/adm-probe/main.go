package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"sync"
	"sync/atomic"
	"time"

	pb "admission/proto"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
)

func main() {
	mode := flag.String("mode", "ratelimit", "ratelimit or shed")
	addr := flag.String("addr", "localhost:9090", "grpc addr")
	org := flag.String("org", "e6-rl-org", "org id")
	durSec := flag.Int("duration", 60, "duration seconds")
	intervalMs := flag.Int("interval_ms", 500, "request interval ms for ratelimit")
	conc := flag.Int("concurrency", 100, "goroutines for shed")
	flag.Parse()

	conn, err := grpc.Dial(*addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		panic(err)
	}
	defer conn.Close()
	client := pb.NewAdmissionServiceClient(conn)

	if *mode == "burstprobe" {
		// Send 60 requests immediately (opens 60s fixed window), wait for Redis TTL expiry (~61s), then send 60 more.
		callOne := func(idx int) bool {
			ctx := metadata.AppendToOutgoingContext(context.Background(), "authorization", "Bearer default-dev-secret-change-me")
			resp, err := client.ValidateExecution(ctx, &pb.ExecutionRequest{
				OrgId:          *org,
				ScenarioId:     fmt.Sprintf("e6-bp-%d-%d", time.Now().UnixNano(), idx),
				Users:          10,
				Duration:       60,
				ApprovalStatus: "APPROVED",
			})
			return err == nil && resp.Allowed
		}
		w1Allowed := 0
		for i := 0; i < 65; i++ {
			if callOne(i) {
				w1Allowed++
			}
		}
		time.Sleep(61 * time.Second)
		w2Allowed := 0
		for i := 65; i < 130; i++ {
			if callOne(i) {
				w2Allowed++
			}
		}
		out, _ := json.Marshal(map[string]any{
			"window1_sent":    65,
			"window1_allowed": w1Allowed,
			"window2_sent":    65,
			"window2_allowed": w2Allowed,
		})
		fmt.Println(string(out))
		return
	}

	if *mode == "ratelimit" {
		total := 0
		allowed := 0
		denied := 0
		perMin := make([]int, (*durSec+59)/60)
		start := time.Now()
		deadline := start.Add(time.Duration(*durSec) * time.Second)
		ticker := time.NewTicker(time.Duration(*intervalMs) * time.Millisecond)
		defer ticker.Stop()

		i := 0
		for time.Now().Before(deadline) {
			<-ticker.C
			if time.Now().After(deadline) {
				break
			}
			i++
			minIdx := int(time.Since(start).Minutes())
			if minIdx >= len(perMin) {
				minIdx = len(perMin) - 1
			}
			ctx := metadata.AppendToOutgoingContext(context.Background(), "authorization", "Bearer default-dev-secret-change-me")
			resp, err := client.ValidateExecution(ctx, &pb.ExecutionRequest{
				OrgId:          *org,
				ScenarioId:     fmt.Sprintf("e6-rl-%d-%d", time.Now().UnixNano(), i),
				Users:          10,
				Duration:       60,
				ApprovalStatus: "APPROVED",
			})
			total++
			if err == nil && resp.Allowed {
				allowed++
				perMin[minIdx]++
			} else {
				denied++
			}
		}
		out, _ := json.Marshal(map[string]any{
			"total":              total,
			"allowed":            allowed,
			"denied":             denied,
			"per_minute_allowed": perMin,
		})
		fmt.Println(string(out))
		return
	}

	var total, allowed, overloadRejected, otherDenied, rpcErr atomic.Int64
	var seq atomic.Int64
	stopAt := time.Now().Add(time.Duration(*durSec) * time.Second)
	var wg sync.WaitGroup
	for g := 0; g < *conc; g++ {
		wg.Add(1)
		go func(gid int) {
			defer wg.Done()
			for time.Now().Before(stopAt) {
				id := seq.Add(1)
				ctx := metadata.AppendToOutgoingContext(context.Background(), "authorization", "Bearer default-dev-secret-change-me")
				resp, err := client.ValidateExecution(ctx, &pb.ExecutionRequest{
					OrgId:          fmt.Sprintf("e6-shed-org-%d", id),
					ScenarioId:     fmt.Sprintf("e6-shed-scen-%d-%d", time.Now().UnixNano(), id),
					Users:          10,
					Duration:       60,
					ApprovalStatus: "APPROVED",
				})
				total.Add(1)
				if err != nil {
					rpcErr.Add(1)
				} else if resp.Allowed {
					allowed.Add(1)
				} else if resp.Reason == "system overloaded" {
					overloadRejected.Add(1)
				} else {
					otherDenied.Add(1)
				}
			}
		}(g)
	}
	wg.Wait()
	tot := total.Load()
	rej := overloadRejected.Load()
	rejPct := 0.0
	if tot > 0 {
		rejPct = float64(rej) / float64(tot) * 100.0
	}
	out, _ := json.Marshal(map[string]any{
		"total":                    tot,
		"allowed":                  allowed.Load(),
		"overload_rejected":        rej,
		"other_denied":             otherDenied.Load(),
		"rpc_errors":               rpcErr.Load(),
		"overload_reject_rate_pct": rejPct,
	})
	fmt.Println(string(out))
}

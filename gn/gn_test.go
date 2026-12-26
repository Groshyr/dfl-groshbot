package gn

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/bwmarrin/discordgo"
)

// The test binary doubles as the child process.
func TestMain(m *testing.M) {
	if mode := os.Getenv("GN_TEST_CHILD"); mode != "" {
		child(mode)
		return
	}
	os.Exit(m.Run())
}

func child(mode string) {
	if mode == "silent" {
		_, _ = io.Copy(io.Discard, os.Stdin)
		return
	}
	if mode == "launcher" { // exits while a process it started holds the output
		cmd := exec.Command(os.Args[0])
		cmd.Env = append(os.Environ(), "GN_TEST_CHILD=silent")
		cmd.Stdin, cmd.Stdout = os.Stdin, os.Stdout
		if cmd.Start() != nil {
			os.Exit(5)
		}
		fmt.Printf("{\"ready\":true,\"protocol\":%d}\n", protocol)
		return
	}
	version := protocol
	if mode == "newer" {
		version++
	}
	fmt.Printf("{\"ready\":true,\"protocol\":%d}\n", version)
	var held []Request
	lines := bufio.NewScanner(os.Stdin)
	for lines.Scan() {
		var req Request
		if json.Unmarshal(lines.Bytes(), &req) != nil {
			os.Exit(3)
		}
		switch req.Args["question"] {
		case "crash":
			os.Exit(4)
		case "ignore":
			continue
		case "flood":
			fmt.Println(strings.Repeat("x", replyLimit+10))
			continue
		case "last":
			respond(req)
			os.Exit(0)
		case "pair": // answered in reverse order once both are here
			if held = append(held, req); len(held) == 2 {
				respond(held[1])
				respond(held[0])
			}
			continue
		}
		respond(req)
	}
}

func respond(req Request) {
	out, _ := json.Marshal(Reply{ID: req.ID, Code: "ok", Messages: []string{
		"for " + req.ID, os.Getenv("DISCORD_SECRET") + os.Getenv("GN_TOKEN"),
	}})
	fmt.Println(string(out))
}

func start(t *testing.T, mode string) *Client {
	t.Helper()
	t.Setenv("GN_TEST_CHILD", mode)
	t.Setenv("DISCORD_SECRET", "leaked")
	t.Setenv("GN_TOKEN", "leaked")
	c := newClient(t.TempDir(), os.Args[0])
	c.pause = 50 * time.Millisecond
	launch(t, c)
	return c
}

func launch(t *testing.T, c *Client) {
	ctx, cancel := context.WithCancel(context.Background())
	stopped := make(chan struct{})
	go func() { c.run(ctx); close(stopped) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-stopped:
		case <-time.After(10 * time.Second):
			t.Error("client did not stop")
		}
	})
}

func (c *Client) up() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.live != nil
}

func waitUp(t *testing.T, c *Client) {
	t.Helper()
	for end := time.Now().Add(20 * time.Second); time.Now().Before(end); time.Sleep(5 * time.Millisecond) {
		if c.up() {
			return
		}
	}
	t.Fatal("module did not start")
}

func ask(id, question string) Request {
	return Request{ID: id, Operation: "gn-ask", RoleIDs: []string{}, Args: map[string]any{"question": question}}
}

// waitAsked returns once the request is registered by another goroutine.
func waitAsked(c *Client, id string) {
	for {
		c.mu.Lock()
		_, asked := c.live.waiting[id]
		c.mu.Unlock()
		if asked {
			return
		}
		time.Sleep(time.Millisecond)
	}
}

func do(c *Client, req Request, limit time.Duration) (Reply, error) {
	ctx, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	return c.Do(ctx, req)
}

func TestRepliesOutOfOrderAndNoSecrets(t *testing.T) {
	c := start(t, "normal")
	waitUp(t, c)
	var both sync.WaitGroup
	for _, id := range []string{"1", "2"} {
		both.Go(func() {
			reply, err := do(c, ask(id, "pair"), 10*time.Second)
			if err != nil || reply.Messages[0] != "for "+id {
				t.Error(id, reply, err)
			} else if reply.Messages[1] != "" {
				t.Error("bot secrets reached the child")
			}
		})
	}
	both.Wait()
}

func TestPlayersAddress(t *testing.T) {
	for _, c := range []struct{ own, players, want string }{
		{"", "https://api.test/", "GN_ONLINE=https://api.test/"},
		{"local/online.json", "https://api.test/", "GN_ONLINE=local/online.json"},
		{"", "", ""},
	} {
		t.Setenv("GN_ONLINE", c.own)
		var got []string
		for _, pair := range childEnv(os.Environ(), c.players) {
			if strings.HasPrefix(pair, "GN_ONLINE=") {
				got = append(got, pair)
			}
		}
		if strings.Join(got, ",") != c.want {
			t.Error(c, got)
		}
	}
}

func TestReplyBeforeExitIsDelivered(t *testing.T) {
	for range 10 { // a fresh client each time, the restart pause grows
		c := start(t, "normal")
		waitUp(t, c)
		if reply, err := do(c, ask("1", "last"), 10*time.Second); err != nil {
			t.Fatal(reply, err)
		}
	}
}

func TestDuplicateRequestIsRejected(t *testing.T) {
	c := start(t, "normal")
	waitUp(t, c)
	first := make(chan error, 1)
	go func() {
		_, err := do(c, ask("1", "pair"), 10*time.Second)
		first <- err
	}()
	waitAsked(c, "1")
	if _, err := do(c, ask("1", "now"), 10*time.Second); err == nil {
		t.Error("duplicate accepted")
	}
	if _, err := do(c, ask("2", "pair"), 10*time.Second); err != nil {
		t.Error(err)
	}
	if err := <-first; err != nil {
		t.Error(err)
	}
}

func TestExitIsNoticedBehindALauncher(t *testing.T) {
	t.Setenv("GN_TEST_CHILD", "launcher")
	c := newClient(t.TempDir(), os.Args[0])
	result := make(chan error, 1)
	go func() { result <- c.serve(context.Background()) }()
	select {
	case <-result:
	case <-time.After(20 * time.Second):
		t.Fatal("exit not noticed")
	}
}

func TestCrashIsReportedAndRestarted(t *testing.T) {
	for _, question := range []string{"crash", "flood"} {
		t.Run(question, func(t *testing.T) {
			c := start(t, "normal")
			waitUp(t, c)
			if _, err := do(c, ask("1", question), 10*time.Second); !errors.Is(err, ErrUnavailable) {
				t.Fatal(err)
			}
			waitUp(t, c)
			if _, err := do(c, ask("2", "now"), 10*time.Second); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestOnlyAHungModuleIsRestarted(t *testing.T) {
	c := start(t, "normal")
	waitUp(t, c)
	old := c.live
	slow := make(chan error, 1)
	go func() {
		_, err := do(c, ask("1", "ignore"), 2*time.Second)
		slow <- err
	}()
	waitAsked(c, "1")
	if _, err := do(c, ask("2", "now"), 10*time.Second); err != nil {
		t.Fatal(err)
	}
	if err := <-slow; !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	select {
	case <-old.done:
		t.Fatal("a responsive module was restarted")
	case <-time.After(200 * time.Millisecond):
	}

	if _, err := do(c, ask("3", "ignore"), 100*time.Millisecond); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	<-old.done
	waitUp(t, c)
	if _, err := do(c, ask("4", "now"), 10*time.Second); err != nil {
		t.Fatal(err)
	}
}

func TestUnusableChildIsNeverLive(t *testing.T) {
	for _, mode := range []string{"newer", "silent"} {
		t.Run(mode, func(t *testing.T) {
			t.Setenv("GN_TEST_CHILD", mode)
			c := newClient(t.TempDir(), os.Args[0])
			c.readyTime = 300 * time.Millisecond
			if err := c.serve(context.Background()); err == nil || c.up() {
				t.Fatal("accepted")
			}
		})
	}
	missing := newClient(t.TempDir(), filepath.Join(t.TempDir(), "python"))
	if missing.serve(context.Background()) == nil {
		t.Fatal("missing Python accepted")
	}
	if _, err := do(missing, ask("1", "now"), time.Second); !errors.Is(err, ErrUnavailable) {
		t.Fatal(err)
	}
}

// discordAPI records what the bot sends instead of calling Discord.
type discordAPI struct {
	mu    sync.Mutex
	calls []string
}

func (d *discordAPI) RoundTrip(r *http.Request) (*http.Response, error) {
	body, _ := io.ReadAll(r.Body)
	d.mu.Lock()
	defer d.mu.Unlock()
	d.calls = append(d.calls, r.Method+" "+string(body))
	return &http.Response{
		StatusCode: http.StatusOK, Header: http.Header{}, Request: r,
		Body: io.NopCloser(bytes.NewReader([]byte("{}"))),
	}, nil
}

func session(t *testing.T) (*discordgo.Session, *discordAPI) {
	s, err := discordgo.New("Bot test")
	if err != nil {
		t.Fatal(err)
	}
	api := &discordAPI{}
	s.Client = &http.Client{Transport: api}
	return s, api
}

func interaction(t *testing.T, member string) *discordgo.Interaction {
	t.Helper()
	var i discordgo.InteractionCreate
	err := json.Unmarshal([]byte(`{"id":"100","application_id":"9","type":2,"token":"t",
		"guild_id":"1","channel_id":"5"`+member+`,"data":{"id":"8","name":"gn-ask","type":1,
		"options":[{"name":"topic","type":3,"value":"rules"},
		{"name":"question","type":3,"value":"metagaming"}]}}`), &i)
	if err != nil {
		t.Fatal(err)
	}
	return i.Interaction
}

const reader = `,"member":{"user":{"id":"7"},"roles":["31"]}`

func TestDiscordRepliesArePrivateAndSilent(t *testing.T) {
	c := start(t, "normal")
	waitUp(t, c)
	s, api := session(t)
	c.answer(context.Background(), s, interaction(t, reader))
	if len(api.calls) != 3 {
		t.Fatal(api.calls)
	}
	if !strings.Contains(api.calls[0], `"type":5`) || !strings.Contains(api.calls[0], `"flags":64`) {
		t.Error("defer is not private:", api.calls[0])
	}
	if !strings.HasPrefix(api.calls[1], "PATCH") || !strings.Contains(api.calls[1], "for 100") {
		t.Error("first message:", api.calls[1])
	}
	if !strings.Contains(api.calls[2], `"flags":64`) {
		t.Error("followup is not private:", api.calls[2])
	}
	for _, call := range api.calls[1:] {
		if !strings.Contains(call, `"parse":[]`) {
			t.Error("mentions allowed:", call)
		}
	}
}

func TestDiscordWithoutModule(t *testing.T) {
	s, api := session(t)
	newClient(t.TempDir(), "").answer(context.Background(), s, interaction(t, reader))
	if len(api.calls) != 2 || !strings.Contains(api.calls[1], unavailable) {
		t.Fatal(api.calls)
	}
}

func TestRequestFromInteraction(t *testing.T) {
	line, _ := json.Marshal(request(interaction(t, reader)))
	want := `{"request_id":"100","operation":"gn-ask","guild_id":"1","channel_id":"5",` +
		`"user_id":"7","role_ids":["31"],"args":{"question":"metagaming","topic":"rules"}}`
	if string(line) != want {
		t.Fatal(string(line))
	}
	line, _ = json.Marshal(request(interaction(t, `,"user":{"id":"7"}`)))
	if !strings.Contains(string(line), `"role_ids":[]`) {
		t.Fatal("private message:", string(line))
	}
}

func TestOtherInteractionsAreLeftToTheBot(t *testing.T) {
	i := interaction(t, reader)
	if !ours(i) {
		t.Error("gn-ask is not handled")
	}
	data := i.ApplicationCommandData()
	data.Name = "darkbot"
	i.Data = data
	if ours(i) {
		t.Error("darkbot is handled")
	}
	if ours(&discordgo.Interaction{Type: discordgo.InteractionMessageComponent}) {
		t.Error("a button is handled")
	}
}

// Set GN_TEST_PYTHON to a Python with requirements.txt to run the real module.
func TestRealModule(t *testing.T) {
	python := os.Getenv("GN_TEST_PYTHON")
	if python == "" {
		t.Skip("GN_TEST_PYTHON is not set")
	}
	source, err := filepath.Abs(".")
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	files, _ := filepath.Glob(filepath.Join(source, "*.py"))
	for _, file := range append(files, filepath.Join(source, "commands.json")) {
		data, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		write(t, filepath.Join(dir, filepath.Base(file)), string(data))
	}
	write(t, filepath.Join(dir, "local/config.json"), `{"guild":"1","archive_roles":["31"],
		"areas":{},"routes":[],"ags_offset":1274,"prefixes":[]}`)
	write(t, filepath.Join(dir, "local/docs/public/rules/r.md"), "1.1 Metagaming is forbidden.\n")

	c := newClient(dir, python)
	launch(t, c)
	waitUp(t, c)
	for member, want := range map[string]string{
		reader: "1.1 Metagaming", `,"member":{"user":{"id":"7"},"roles":[]}`: "Access denied",
	} {
		s, api := session(t)
		c.answer(context.Background(), s, interaction(t, member))
		if len(api.calls) != 2 || !strings.Contains(api.calls[1], want) {
			t.Error(want, api.calls)
		}
	}
}

func write(t *testing.T, path, text string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
}

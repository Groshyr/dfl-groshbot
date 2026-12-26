package gn

import (
	"context"
	_ "embed"
	"encoding/json"
	"log"
	"path/filepath"
	"runtime"
	"time"

	"github.com/bwmarrin/discordgo"
)

const (
	replyTime   = 100 * time.Second
	unavailable = "GN module unavailable"
)

//go:embed commands.json
var manifest []byte

var commands = func() map[string]bool {
	var list []struct {
		Name string `json:"name"`
	}
	if err := json.Unmarshal(manifest, &list); err != nil {
		panic("gn: commands.json: " + err.Error())
	}
	names := map[string]bool{}
	for _, command := range list {
		names[command.Name] = true
	}
	return names
}()

// Attach serves the gn-* commands of a bot until ctx ends. Call it once per process.
// dir is this directory at run time, an empty one turns the module off. An empty
// python means the virtual environment inside dir. players is the address of the
// players online API, used unless GN_ONLINE names another source.
// It never registers commands: that is done once with commands.py.
func Attach(ctx context.Context, s *discordgo.Session, dir, python, players string) {
	if dir == "" {
		return
	}
	if python == "" {
		python = filepath.Join(dir, ".venv", "bin", "python")
		if runtime.GOOS == "windows" {
			python = filepath.Join(dir, ".venv", "Scripts", "python.exe")
		}
		// A relative program path would be resolved against the child's directory.
		if full, err := filepath.Abs(python); err == nil {
			python = full
		}
	}
	client := newClient(dir, python)
	client.players = players
	go client.run(ctx)
	s.AddHandler(func(s *discordgo.Session, i *discordgo.InteractionCreate) {
		if ours(i.Interaction) {
			client.answer(ctx, s, i.Interaction)
		}
	})
}

// ours leaves every other command to the bot.
func ours(i *discordgo.Interaction) bool {
	return i.Type == discordgo.InteractionApplicationCommand &&
		commands[i.ApplicationCommandData().Name]
}

func request(i *discordgo.Interaction) Request {
	data := i.ApplicationCommandData()
	req := Request{
		ID:        i.ID,
		Operation: data.Name,
		GuildID:   i.GuildID,
		ChannelID: i.ChannelID,
		RoleIDs:   []string{},
		Args:      map[string]any{},
	}
	if i.Member != nil {
		req.UserID = i.Member.User.ID
		req.RoleIDs = append(req.RoleIDs, i.Member.Roles...)
	}
	for _, option := range data.Options {
		req.Args[option.Name] = option.Value
	}
	return req
}

func (c *Client) answer(ctx context.Context, s *discordgo.Session, i *discordgo.Interaction) {
	err := s.InteractionRespond(i, &discordgo.InteractionResponse{
		Type: discordgo.InteractionResponseDeferredChannelMessageWithSource,
		Data: &discordgo.InteractionResponseData{Flags: discordgo.MessageFlagsEphemeral},
	})
	if err != nil {
		log.Printf("gn: defer: %v", err)
		return
	}
	ctx, cancel := context.WithTimeout(ctx, replyTime)
	defer cancel()
	messages := []string{unavailable}
	reply, err := c.Do(ctx, request(i))
	if err != nil {
		log.Printf("gn: %v", err)
	} else if len(reply.Messages) > 0 {
		messages = reply.Messages
	}

	silent := &discordgo.MessageAllowedMentions{Parse: []discordgo.AllowedMentionType{}}
	_, err = s.InteractionResponseEdit(i, &discordgo.WebhookEdit{
		Content: &messages[0], AllowedMentions: silent,
	})
	for _, message := range messages[1:] {
		if err != nil {
			break
		}
		_, err = s.FollowupMessageCreate(i, true, &discordgo.WebhookParams{
			Content:         message,
			AllowedMentions: silent,
			Flags:           discordgo.MessageFlagsEphemeral,
		})
	}
	if err != nil {
		log.Printf("gn: reply: %v", err)
	}
}

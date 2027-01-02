# Your first ten minutes

Each step can be sent on its own in a chat. You need a computer with Ubuntu that
stays on, about 25 GB of free disk space, and a Claude subscription. (Or a
[model of your own](local-model.md); then step 3 is left out.) Tried on Ubuntu 26.04 and 24.04.

**1. Start the installer.** Open the program *Terminal* on that computer, copy this
line into it and press Enter:

```
bash -c "$(wget -qO- https://raw.githubusercontent.com/jcronq/alice/master/get-alice.sh)"
```

**2. Answer its questions.** Where something stands in brackets, `[y]` for example,
Enter is the right answer. It asks for your computer's password (you don't see it
while you type), how you pay for the model, and what Alice should call you.

**3. Sign in to Claude** when it says so. A long address appears. Open it on any
device, sign in, and copy the code it shows you back into the Terminal.

**4. Wait.** 10 to 20 minutes, longer on an old computer. Nothing to do.

**5. Open the app.** At the end the Terminal shows an address like
`http://192.168.1.20:8089` and a code like `K7QM-4XWP`. Your phone has to be in the
same Wi-Fi. Type the address into its browser, then the code, your first name, and a
new password. The code works for 30 minutes. For another one: `alice-app code`

**6. Say hello.** Write to her as you would to a person: "Hello Alice, what can you
do for me?"

**7. Put her on your phone's home screen.** iPhone: Share, then "Add to Home Screen".
Android: the three dots, then "Add to Home screen".

That's it. Everything else is under your initial, top right.

---

## Later, if you like

**Talking instead of typing.** Your initial → Config → Talking. It says how big the
download is and tests whether your computer is fast enough. The microphone also needs
the next step, unless you sit at the computer itself.

**Away from home, and the microphone on your phone.** The address from step 5 only
works in your own Wi-Fi, and phones allow the microphone only on addresses with
`https`. Tailscale solves both: a private connection between your own devices, free
for personal use. Nobody else can open the address.

1. On the computer, in the Terminal: `curl -fsSL https://tailscale.com/install.sh | sh`
   and then `sudo tailscale up`. Open the address it shows and make an account.
2. On the phone: install the app *Tailscale* and sign in with the same account.
3. On the computer: `sudo tailscale serve --bg 8088`. If it asks you to switch on
   HTTPS, open the address it shows and agree. It then prints an address such as
   `https://my-pc.tail1234.ts.net`.
   The computer's name in it ends up in a public list of certificates (nobody can open it
   from there), so rename the computer in Tailscale first if the name says too much.
4. Tell Alice's app: `alice-app address https://my-pc.tail1234.ts.net`
5. Open that address on the phone from now on.

Use `serve`, never `tailscale funnel`: that would put the app on the public internet.

**Another name.** Your initial → Profile & sign-in → Your name. There are two, and they have
nothing to do with each other: the one you sign in with, and what Alice calls you. For the first
it asks for your password or a passkey. Your devices stay signed in, and everything stays where it is.

## What works where

| | `http://192.168…` at home | On the computer, `http://localhost:8089` | `https://…ts.net` |
|---|---|---|---|
| Chat, tasks, settings | yes | yes | yes, also away |
| Hearing her replies | yes | yes | yes |
| Microphone, sign-in by face or fingerprint | no | yes | yes |
| Notifications | no | yes | yes |

At home without `https`, somebody in your own Wi-Fi with the right tools could read
along, your password included. In a Wi-Fi you share with strangers, use Tailscale.

## If something doesn't work

| | |
|---|---|
| The page doesn't open on the phone | Same Wi-Fi? A guest Wi-Fi often doesn't reach other devices. On the computer: `alice-app` |
| "No code waiting", or the code expired | `alice-app code` |
| Forgot the password or the name | `alice-app code --reset`. It signs out every device |
| `alice-app: command not found` | Close the Terminal and open it again |
| "My sign-in for the AI model isn't accepted" | The app: your initial → Credentials. Put a new key or token in, then Restart. A new token: `claude setup-token` on any computer with Claude Code |
| She doesn't answer | `docker logs --tail 50 alice`, and send what it says to whoever helps you |
| The computer has a new address | `alice-app` shows it. Most routers can keep it fixed |

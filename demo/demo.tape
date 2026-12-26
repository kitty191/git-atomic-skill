# VHS recording script for git-atomic-skill
# Expects a prepared demo repo at /tmp/git-atomic-demo and plan at /tmp/plan.json.
# Run from the repository root: vhs demo/demo.tape

Output assets/demo.gif

Set Shell "zsh"
Set Theme "Catppuccin Mocha"
Set Width 1080
Set Height 620
Set FontSize 16
Set Padding 24
Set Framerate 30
Set TypingSpeed 35ms

Hide
Type `export PATH="$PWD/scripts:/opt/homebrew/bin:$PATH"`
Enter
Type `export PROMPT='%F{117}demo-api%f %F{114}❯%f ' RPROMPT=''`
Enter
Type "cd /tmp/git-atomic-demo && clear"
Enter
Sleep 500ms
Show

Type "git status -s"
Enter
Sleep 1.4s

Type "git_atomic.py inspect --max-preview-lines 1"
Enter
Sleep 2s

Type `git_atomic.py verify --plan /tmp/plan.json --check "python3 -m unittest"`
Enter
Sleep 2.4s

Type "git_atomic.py apply --plan /tmp/plan.json"
Enter
Sleep 2s

Type "git log --oneline -n 5"
Enter
Sleep 3.2s

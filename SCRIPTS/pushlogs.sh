cd /home/pi/GuionBot/guionbot-dev
git checkout chatgpt
journalctl -u guionbot.service $* > bot.log
git add bot.log
git commit -m update
git push

cd /home/pi/GuionBot/warstats
git checkout chatgpt
journalctl -u guionbot-rpc.service $* > rpc.log
git add rpc.log
git commit -m update
git push

cddev
git checkout chatgpt
logbot $* > bot.log
git add bot.log
git commit -m update
git push

cdrpc
git checkout chatgpt
logrpc $* > rpc.log
git add rpc.log
git commit -m update
git push

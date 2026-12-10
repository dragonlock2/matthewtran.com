#!/bin/sh

smbd
trap 'echo "stopping smbd..."' SIGTERM SIGINT
sleep infinity &
wait $!

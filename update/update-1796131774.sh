#!/bin/bash

chown -R root:root  /usr/local/bin/*
chmod 655 /usr/local/bin/*

rm -rf /home/*/Desktop
rm -rf /etc/skel/Desktop

apt-get install -y gnome-disk-utility



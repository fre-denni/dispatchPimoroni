### DispatchPimoroni

<img src="/assets/FirstMail.jpeg" alt="A photo of the first email rendered on the e-ink screens" width="200">

Update of the [DispatchPi](https://github.com/malcolmosh/dispatchPi) project using two 4.0" Inky Impression E-ink screens for pimoroni, and two raspberry pi zero w that I had lying around.

The main differences with the OG code is that the `inky` library of pimoroni permits to have the script to convert the images for the e-ink on the pi, so the overall setup is easier. There are also some handy code to help change wifi connection. The photo are saved locally, for now it only display the most recent one.

If you want to recreate it, feel free to do so! The overall cost of the project has been around 130 € (for both screens), but this is because I ordered directly from the UK, so TAXES were involved. I'm guessing a mouser or digikey order strategically done on Black Friday could decrease significanlty the cost. Obv, I had the Pis for free, so that also is a factor.

---

Here there is a handy recap of all the step you need to do for recreate this project:

1. Create a Gmail account for the frames. De-activate all smartfeatures, as barebon as possible. Turn on 2-Step Verification and generate an app password. Save it!
2. Create the Gmail labels for the mails "Mostrate" and "Ignorate". It is implied that the alias for each frame will be: `mail.name+a@gmail.com` and `mail.name+b@gmail.com`
3. Create an SSH key on your PC if you don't have one, on Mac you can do it as: `ssh-keygen -t ed25519.` Copy the public key with `pbcopy < ~/.ssh/id_ed25519.pub.`
4. Flash the Raspberry Pi OS system lite (the one with no desktop). Leave write verification enabled and ssh access
5. Other options: hostname as frame-a and frame-b
6. Do the classic gingamaring on the Pi: `update`, `upgrade` and then `reboot`
7. Enable SPI and I2C interfaces with `raspi-config`
8. Install these libraries, then reboot

```shell
sudo apt install -y git python3-pil python3-numpy python3-venv python3-dev \
  python3-psutil python3-qrcode fonts-dejavu fonts-liberation \
  ffmpeg libheif-examples iw dnsmasq-base
```

9. Power-off, then attach the inky screen and then clone the git repository: `git clone https://github.com/pimoroni/inky && cd inky && ./install.sh`, answer yes to everything.
10. Check the overlay. `/boot/firmware/config.txt` must contain `dtoverlay=spi0-0cs` add it if it's missing, then reboot.
11. Activate the venv and then install with pip: `pip install imap-tools`
12. Clone this repository: `git clone https://github.com/fre-denni/dispatchPimoroni.git dispatch/`
13. Create the config.toml file, remember to update all the "USER" and "UTENTE", and the gmail and hotspot references with your own:

```shell
cd ~/dispatch
cp config.example.toml config.toml
chmod 600 config.toml
nano config.toml #and modify!
```

14. Install the captive-portal dns: `sudo cp dispatch-captive.conf /etc/NetworkManager/dnsmasq-shared.d/`
15. Install services:

```shell
sed -i "s/UTENTE/$USER/g" dispatch.service wifi-setup.service
sudo cp dispatch.service wifi-setup.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dispatch wifi-setup
```

16. Test and have fun!

---

This code is provided as it is, free for every usage and use, apart for evil.

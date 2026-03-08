# <img src="https://raw.githubusercontent.com/thenewlegend/MirrorSafe/refs/heads/main/mirrorsafe.ico" width="38"> MirrorSafe

MirrorSafe is a lightweight desktop application for simple and reliable folder backups with a clean graphical interface and runs quietly in the system tray. It mirrors files from a **source directory** to a **destination directory**, with optional incremental copying and scheduled backups.

<img width="1919" height="1079" alt="image" src="https://github.com/user-attachments/assets/a7b9d31f-9d9b-4aae-be16-3868ff43cdf0" />


---

## Use Case

MirrorSafe is designed for users who want a straightforward way to back up important folders without complicated setup.

Typical scenarios:

* Backing up files to an **external drive**
* Keeping a **secondary copy of important documents**
* Running **scheduled backups automatically**
* Maintaining an **exact mirror of a folder**

Example:

```
Source:      C:/Users/You/Documents
Destination: D:/Backups/Documents
```

MirrorSafe keeps the destination synchronized with the source.

---

## Features

* Simple graphical interface
* Incremental backup support
* Mirror mode (exact folder replication)
* Scheduled backups
* System tray operation
* Activity log viewer
* Multi-threaded file copying
* Cancelable backups
* Persistent configuration

---

## Requirements

* Python **3.9 or later**

Python dependencies:

```
PySide6
psutil
appdirs
```

---

## Installation

Clone the repository:

```
git clone https://github.com/thenewlegend/mirrorsafe.git
cd mirrorsafe
```

Install dependencies:

```
pip install PySide6 psutil appdirs
```

---

## Running the Application

Run the program:

```
python mirrorsafe.py
```

The GUI will open where you can:

1. Choose a **Source folder**
2. Choose a **Destination folder**
3. Select backup options
4. Click **Start**

The application can be minimized and will continue running in the **system tray**.

---

## Additional Backup Modes

### Incremental Mode

Only files that changed since the previous backup are copied.
This reduces backup time and disk usage.

### Mirror Mode

The destination becomes an exact replica of the source:

* New files are copied
* Modified files are replaced
* Files removed from the source are deleted from the destination

---

## Configuration and Logs

MirrorSafe stores configuration and logs in the user configuration directory.

Typical location:

```
~/.config/MirrorSafe/
```

Files created:

```
config.json
manifest.json
mirrorsafe.log
```

Purpose:

* **config.json** – stores user settings
* **manifest.json** – tracks files for incremental backups
* **mirrorsafe.log** – records backup activity

---

## How It Works

MirrorSafe scans the source directory and determines which files need copying.

Files are copied using **parallel workers** to improve performance.
Progress is tracked in real time, and operations can be stopped safely.

Temporary `.part` files are used during copying to prevent incomplete backups.

---

## AI Assistance Disclosure

Portions of this project were developed with assistance from AI-based coding tools.

## License

MIT License




"""
Put some everyday office files on the file server, so the demo looks lived in.

    python scripts/seed_files.py

Each file is uploaded over WebDAV by a person who is allowed to write to that share, the same way
someone at the practice would save it from a mapped network drive. Running it again just replaces
the files. Everything here is made up: there is no patient information.
"""
import base64
import sys
import urllib.error
import urllib.parse
import urllib.request

DAV = "http://localhost:8090/"
PASSWORD = "Riverbend-Demo-2026"

FILES = {
    ("mlopez", "Front Desk/Insurance phone numbers.txt"): """\
Insurance verification lines (updated December 2026)

Delta Smile Plan        800-555-0142   option 2, then 4
BrightCare Dental       800-555-0178   ask for provider services
Keystone Mutual         888-555-0119   fax claims to 888-555-0120
Lakeside Health PPO     877-555-0163   portal first, phone if it's down
""",
    ("mlopez", "Front Desk/Opening checklist.txt"): """\
Front desk opening checklist

[ ] Turn on the check-in tablet and the card reader
[ ] Print today's schedule (Dentrix > Appointment Book > Print)
[ ] Check the voicemail and write call-backs on the whiteboard
[ ] Restock intake forms and pens in the waiting room
[ ] If the scanner won't connect, restart it before calling IT (ext. 210)
""",
    ("jpark", "Front Desk/Holiday hours sign.txt"): """\
Riverbend Dental Group: holiday hours

Wed Dec 24   8:00 to 12:00
Thu Dec 25   closed
Fri Dec 26   closed
Wed Dec 31   8:00 to 12:00
Thu Jan 1    closed
""",
    ("lbennett", "Clinical/Sterilization log - December.csv"): """\
date,cycle,autoclave,load,temp_c,minutes,spore_test,initials
2026-12-14,1,A,instruments,134,4,,LB
2026-12-14,2,A,handpieces,134,4,,LB
2026-12-15,1,A,instruments,134,4,pass,OH
2026-12-15,2,B,instruments,134,4,,OH
2026-12-16,1,A,instruments,134,4,,LB
""",
    ("ohughes", "Clinical/Supply order - week 51.csv"): """\
item,qty,unit,vendor,urgent
Nitrile gloves M,20,box,Henry Supply,no
Prophy paste mint,4,box,Henry Supply,no
Sterilization pouches 3.5x10,6,box,Patterson,yes
Fluoride varnish,2,pack,Patterson,no
""",
    ("radams", "Management/Budget 2027 - draft.csv"): """\
category,2026_actual,2027_budget,note
IT and software,18400,21000,new file server hardware
Dental supplies,96200,99000,
Staff training,7300,9500,CPR renewals and OSHA
Marketing,12000,10000,
""",
    ("radams", "Management/Staff meeting notes 2026-12-12.txt"): """\
Staff meeting, Dec 12

- New file server is live. Everyone signs in with their usual account.
- Shared folders replace the USB stick at the front desk. Please stop using it.
- Holiday hours are in Front Desk > Holiday hours sign.txt
- Next meeting: Jan 9
""",
    ("scarter", "Everyone/Guest Wi-Fi.txt"): """\
Guest Wi-Fi

Network:  Riverbend-Guest
Password: changes every Monday, ask the front desk

The guest network can't reach the office computers or the file server. That's on purpose.
""",
    ("scarter", "Everyone/How to reach IT.txt"): """\
How to reach IT

1. Email helpdesk@riverbend.example or call ext. 210.
2. Say what you were doing and what you saw. A photo of the screen helps.
3. Locked out? Sam can reset your password in a couple of minutes.

Never share your password, including with IT.
""",
}


def put(user, path, body):
    req = urllib.request.Request(DAV + urllib.parse.quote(path), data=body.encode(), method="PUT")
    token = base64.b64encode(f"{user}:{PASSWORD}".encode()).decode()
    req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError as e:
        print(f"Can't reach the file server at {DAV} ({e}). Is the homelab running?")
        sys.exit(1)


def main():
    failed = 0
    for (user, path), body in FILES.items():
        status = put(user, path, body)
        ok = status in (200, 201, 204)
        failed += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {path}  (as {user}{'' if ok else f', HTTP {status}'})")
    print(f"{len(FILES) - failed} of {len(FILES)} files uploaded.")
    return failed


if __name__ == "__main__":
    sys.exit(main())

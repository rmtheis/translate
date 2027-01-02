#!/usr/bin/env python3
"""Point the Play descriptions of the Sardinian translator at the source page.

Replaces the old GitHub address in the live en-US and it-IT full descriptions with
www.qvyshift.com/translate-source and changes nothing else. Dry run by default
(stages the texts, runs Play's validation, deletes the edit); --commit publishes.
Run it with the first release whose About text shows the new address.

    /usr/local/bin/python3 scripts/update_listing_source.py [--commit]
"""
import sys

from upload_to_play import PACKAGE, build_service

OLD = {"en-US": "github.com/rmtheis/translate (sardu folder)",
       "it-IT": "github.com/rmtheis/translate (cartella sardu)"}
NEW = "www.qvyshift.com/translate-source"

edits = build_service().edits()
edit = edits.insert(packageName=PACKAGE, body={}).execute()["id"]
done = False
try:
    for listing in edits.listings().list(packageName=PACKAGE, editId=edit).execute()["listings"]:
        lang, text = listing["language"], listing["fullDescription"]
        if NEW in text:
            print(f"{lang}: already there")
            continue
        if lang not in OLD or text.count(OLD[lang]) != 1:
            sys.exit(f"{lang}: the old address is not there exactly once; nothing changed")
        listing["fullDescription"] = text.replace(OLD[lang], NEW)
        edits.listings().update(packageName=PACKAGE, editId=edit, language=lang, body=listing).execute()
        print(f"{lang}: " + next(l for l in listing["fullDescription"].splitlines() if NEW in l))
    edits.validate(packageName=PACKAGE, editId=edit).execute()
    if "--commit" in sys.argv[1:]:
        edits.commit(packageName=PACKAGE, editId=edit).execute()
        done = True
        print("committed")
    else:
        print("dry run: valid, nothing published")
finally:
    if not done:
        edits.delete(packageName=PACKAGE, editId=edit).execute()

#!/bin/bash
# Prepare and mail src/mainline/patches/0007 (musb PIO scatterlist offset) upstream.
#
#   submit-musb-patch.sh prepare   fetch usb-linus, apply, compile, sign off, checkpatch
#   submit-musb-patch.sh show      print the prepared mail and its recipients
#   submit-musb-patch.sh test      mail it to yourself only
#   submit-musb-patch.sh send      mail it to the maintainers and the public lists
#   submit-musb-patch.sh clean     delete the work directory
#
# Nothing leaves this machine before "test" or "send", and "send" asks first.
#
# Environment:
#   WORK          work directory, about 500 MB     (default ~/.cache/musb-upstream)
#   SMTP_SERVER, SMTP_PORT, SMTP_ENC, SMTP_USER    (default: guessed from user.email)
#   ATTRIBUTION   last trailer of the commit; set it empty to leave it out
#   NO_BUILD=1    skip the compile test (then fix the "Compile-tested" claim: option e)
set -euo pipefail

TREE=https://git.kernel.org/pub/scm/linux/kernel/git/gregkh/usb.git
TREE_BRANCH=usb-linus
FILE=drivers/usb/musb/musb_host.c
WORK=${WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/musb-upstream}
LINUX=$WORK/linux
OUT=$WORK/outgoing
MSG=$WORK/commit-msg.txt
ATTRIBUTION=${ATTRIBUTION-Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>}

die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }
need() { command -v "$1" >/dev/null || die "$1 not found (try: sudo apt install $2)"; }

NAME=$(git config user.name)   || die "set git config user.name"
EMAIL=$(git config user.email) || die "set git config user.email"

write_message() {
	cat > "$MSG" <<'EOF'
usb: musb: host: don't add the sg offset twice in PIO TX

A PIO OUT URB without a transfer_buffer gets its first packet through a
sg_mapping_iter. sg_miter.addr already includes the offset of the sg
entry, but musb_ep_program() adds urb->sg->offset again. With a nonzero
offset the first packet is read from the wrong address: wrong data is
sent, or the read faults if that address is past the mapped page. The
packets that follow are loaded by musb_host_tx(), which uses
sg_miter.addr as it is.

With usb-storage this needs CONFIG_HIGHMEM, because usb_sg_init() leaves
transfer_buffer NULL only for highmem pages, and a sub-page write. The
highmem check in usb-storage does not catch it, as musb sets HCD_DMA even
if it is built PIO only.

Drop urb->actual_length too: for bulk and interrupt URBs it is always 0
if buf is NULL.

Seen as an oops when writing to a USB stick on an LG TV (MediaTek MT5398,
6.12.119, MUSB_PIO_ONLY, out-of-tree musb glue). Tested there with this
change and a debug switch that selects the old address, using O_DIRECT
writes of 512 to 4096 bytes from highmem, read back from the stick:

  sg offset            old address               new address
  0                    correct                   correct
  0x200, 0x400, 0x600  first 512 bytes wrong     correct
  0x800, 0xe00         not mapped (probed only)  correct

Only compile-tested on the current tree.

Claude Code (Claude Opus 5.5) was used to diagnose the oops, to write and
run the test, and to write this fix and changelog.

Fixes: 8e8a55165469 ("usb: musb: host: Handle highmem in PIO mode")
Cc: stable@vger.kernel.org
EOF
}

apply_fix() {
	# Tabs matter below: keep them when editing this file.
	git -C "$LINUX" apply - <<'EOF'
--- a/drivers/usb/musb/musb_host.c
+++ b/drivers/usb/musb/musb_host.c
@@ -821,8 +821,7 @@ static void musb_ep_program(struct musb *musb, u8 epnum,
 					sg_miter_stop(&qh->sg_miter);
 					goto finish;
 				}
-				buf = qh->sg_miter.addr + urb->sg->offset +
-					urb->actual_length;
+				buf = qh->sg_miter.addr;
 				load_count = min_t(u32, load_count,
 						qh->sg_miter.length);
 				musb_write_fifo(hw_ep, load_count, buf);
EOF
}

fetch_tree() {
	mkdir -p "$WORK"
	if [ ! -d "$LINUX/.git" ]; then
		git init -q "$LINUX"
		git -C "$LINUX" remote add origin "$TREE"
	fi
	# Enough of the tree to compile one file in drivers/usb, not the full 1.7 GB.
	git -C "$LINUX" sparse-checkout set --no-cone --stdin <<'EOF'
/*
!/Documentation/
!/drivers/
!/sound/
!/tools/testing/
!/tools/perf/
!/arch/
!/samples/
!/rust/
!/fs/
!/net/
/arch/x86/
/arch/Kconfig
/drivers/usb/
/Documentation/process/
Kconfig*
Makefile*
Kbuild*
EOF
	git -C "$LINUX" fetch --depth=1 origin "$TREE_BRANCH"
	git -C "$LINUX" checkout -q -f -B musb-sg-offset FETCH_HEAD
	BASE=$(git -C "$LINUX" rev-parse FETCH_HEAD)
	git -C "$LINUX" log -1 --format='base: %h %s (%cs)' "$BASE"
}

compile() {
	local log=$WORK/build.log
	(
		cd "$LINUX"
		export ARCH=i386
		make -s allnoconfig
		scripts/config -e HIGHMEM4G -d NOHIGHMEM -e PCI -e USB_SUPPORT -e USB \
			-e USB_GADGET -e USB_MUSB_HDRC -e USB_MUSB_HOST \
			-e MUSB_PIO_ONLY -e NOP_USB_XCEIV
		make -s olddefconfig
		grep -q '^CONFIG_HIGHMEM=y' .config && grep -q '^CONFIG_MUSB_PIO_ONLY=y' .config
	) || die "could not configure the kernel"
	rm -f "$LINUX/${FILE%.c}.o"
	make -C "$LINUX" ARCH=i386 W=1 -j"$(nproc)" "${FILE%.c}.o" > "$log" 2>&1 ||
		{ tail -20 "$log"; die "compile failed, see $log"; }
	if grep -E "${FILE##*/}.*(warning|error):" "$log"; then
		die "compiler warnings in $FILE"
	fi
	echo "compiled $FILE without warnings"
}

# People go to To:, lists to Cc:. Fills TO and CC.
recipients() {
	local gm=(./scripts/get_maintainer.pl --no-tree --no-git --no-git-fallback
		--nofixes --norolestats)
	mapfile -t TO < <(cd "$LINUX" && "${gm[@]}" --nol "$PATCH")
	mapfile -t CC < <(cd "$LINUX" && "${gm[@]}" --nom --nor --l "$PATCH")
	CC+=(stable@vger.kernel.org)
	[ "${#TO[@]}" -gt 0 ] && [ "${#CC[@]}" -gt 1 ] || die "get_maintainer.pl found nobody"
}

find_patch() {
	local f=("$OUT"/*.patch)
	[ "${#f[@]}" = 1 ] && [ -f "${f[0]}" ] || die "run \"$0 prepare\" first"
	PATCH=${f[0]}
	[ ! "$MSG" -nt "$PATCH" ] ||
		die "$MSG changed after the patch was prepared: run \"$0 prepare\" again"
}

show() {
	find_patch
	recipients
	cat "$PATCH"
	printf '\nFrom: %s <%s>\n' "$NAME" "$EMAIL"
	printf 'To:   %s\n' "${TO[@]}"
	printf 'Cc:   %s\n' "${CC[@]}"
}

prepare() {
	need perl perl
	if [ -z "${NO_BUILD:-}" ]; then
		need gcc gcc; need make make; need flex flex; need bison bison; need bc bc
	fi

	step "Fetching $TREE_BRANCH (about 270 MB the first time)"
	fetch_tree

	step "Applying the fix"
	grep -q 'sg_miter.addr + urb->sg->offset' "$LINUX/$FILE" ||
		die "the bug is no longer in $TREE_BRANCH; somebody may have fixed it"
	apply_fix
	git -C "$LINUX" diff --stat

	if [ -z "${NO_BUILD:-}" ]; then
		step "Compiling"
		compile
	fi

	[ -f "$MSG" ] || write_message

	local answer
	while :; do
		step "Commit message ($MSG)"
		cat "$MSG"
		cat <<EOF

Read the message and the diff. Check that:
  - every statement is true, above all the hardware test and the use of tools
  - you understand the change and can answer review comments about it
  - you can certify the Developer Certificate of Origin, https://developercertificate.org
"yes" adds: Signed-off-by: $NAME <$EMAIL>
Your name and email address will be public and archived permanently.
EOF
		read -r -p "[yes / e = edit the message / no] " answer || die "no answer"
		case $answer in
		yes) break ;;
		e) "${VISUAL:-${EDITOR:-nano}}" "$MSG" ;;
		no) die "not signed off, nothing prepared" ;;
		esac
	done

	{
		cat "$MSG"
		printf 'Signed-off-by: %s <%s>\n' "$NAME" "$EMAIL"
		[ -z "$ATTRIBUTION" ] || printf '%s\n' "$ATTRIBUTION"
	} | git -C "$LINUX" -c user.name="$NAME" -c user.email="$EMAIL" -c commit.gpgsign=false \
		commit -q -F - -- "$FILE"

	rm -rf "$OUT"
	rm -f "$WORK/sent"
	git -C "$LINUX" format-patch -q -1 --base="$BASE" -o "$OUT"
	find_patch

	step "checkpatch"
	# UNKNOWN_COMMIT_ID: the Fixes: commit is not in this shallow clone.
	(cd "$LINUX" && ./scripts/checkpatch.pl --no-tree --strict --ignore UNKNOWN_COMMIT_ID \
		"$PATCH") || echo "(checkpatch is not clean: read the output above)"

	step "Prepared mail"
	show
	printf '\nNext: %s test\n' "$0"
}

smtp_setup() {
	[ -x "$(git --exec-path)/git-send-email" ] || command -v git-send-email >/dev/null ||
		die "git send-email not found (try: sudo apt install git-email)"

	# An explicit setting wins, then git's own sendemail.* settings, then a guess.
	SMTP=()
	if [ -z "${SMTP_SERVER:-}" ]; then
		if git config sendemail.smtpserver >/dev/null; then
			return
		fi
		case $EMAIL in
		*@gmail.com)
			SMTP_SERVER=smtp.gmail.com SMTP_PORT=587 SMTP_ENC=tls
			echo "Gmail: the password asked for is an app password,"
			echo "https://myaccount.google.com/apppasswords" ;;
		*)	die "set SMTP_SERVER (and SMTP_PORT, SMTP_ENC, SMTP_USER) for $EMAIL" ;;
		esac
	fi
	SMTP=(--smtp-server="$SMTP_SERVER" --smtp-server-port="${SMTP_PORT:-587}"
		--smtp-encryption="${SMTP_ENC:-tls}" --smtp-user="${SMTP_USER:-$EMAIL}")
}

# Arguments: the --to and --cc options. suppress-cc=all: only these get the mail
# (git would otherwise add every address in the trailers).
mail_patch() {
	git -C "$LINUX" send-email "${SMTP[@]}" --from="$NAME <$EMAIL>" --suppress-cc=all \
		--no-to --no-cc --no-bcc --confirm=never --no-annotate "$@" "$PATCH"
}

test_mail() {
	find_patch
	smtp_setup
	mail_patch --to="$EMAIL"
	cat <<EOF

Save the raw message from your mailbox ("Show original" in Gmail) and check that it applies:
  git -C $LINUX checkout -q --detach HEAD~1 && git -C $LINUX am FILE
  git -C $LINUX checkout -q musb-sg-offset
Then: $0 send
EOF
}

send() {
	[ -t 0 ] || die "send needs a terminal"
	[ ! -e "$WORK/sent" ] || die "already sent on $(cat "$WORK/sent")"
	find_patch
	smtp_setup
	show
	local answer args=() a
	printf '\nThis is public and cannot be recalled.\n'
	read -r -p "Type SEND to mail it: " answer || die "no answer"
	[ "$answer" = SEND ] || die "not sent"
	for a in "${TO[@]}"; do args+=(--to="$a"); done
	for a in "${CC[@]}"; do args+=(--cc="$a"); done
	mail_patch "${args[@]}"
	date > "$WORK/sent"
	echo "Sent. It should appear on https://lore.kernel.org/linux-usb/ within minutes."
}

case ${1:-} in
prepare) prepare ;;
show)    show ;;
test)    test_mail ;;
send)    send ;;
clean)   rm -rf "$LINUX" "$OUT" "$MSG" "$WORK/build.log" "$WORK/sent"
         rmdir "$WORK" 2>/dev/null || true ;;
*)       sed -n '2,/^set -euo/{/^#/s/^# \{0,1\}//p}' "$0"; exit 1 ;;
esac

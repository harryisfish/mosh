use std::collections::BTreeMap;
use std::io::{self, Write};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use anyhow::Result;
use mosh_rs::display::{Display, Graphics, PredictionPolicy};
use mosh_rs::input::{
    EscapeAction, EscapeSequence, InputDecoder, InputRejection, LocalEvent, MAX_INPUT_CHUNK,
    PasteAdmission,
};
use mosh_rs::model::*;
use mosh_rs::{state, terminal::TerminalModel, transport};
use tattoy_wezterm_term::{Terminal, TerminalConfiguration, TerminalSize};

const VIEWPORT: Size = Size {
    cols: 16,
    rows: 4,
    pixel_width: 160,
    pixel_height: 80,
};

#[derive(Debug)]
struct Config;
impl TerminalConfiguration for Config {
    fn color_palette(&self) -> tattoy_wezterm_term::color::ColorPalette {
        Default::default()
    }
    fn enable_kitty_graphics(&self) -> bool {
        true
    }
    fn scrollback_size(&self) -> usize {
        0
    }
}

fn terminal() -> Terminal {
    Terminal::new(
        TerminalSize {
            rows: 4,
            cols: 16,
            pixel_width: 160,
            pixel_height: 80,
            dpi: 96,
        },
        Arc::new(Config),
        "mosh-verify",
        "0",
        Box::new(std::io::sink()),
    )
}

fn cell(x: u16, text: &str, width: u8) -> Cell {
    Cell {
        x,
        text: text.into(),
        width,
        style: Style::default(),
        images: Vec::new(),
    }
}

fn frame(revision: u64, base: Option<u64>, resources: Vec<ResourceMeta>) -> Frame {
    Frame {
        epoch: 1,
        revision,
        base,
        echo_through: 0,
        size: Size {
            cols: 16,
            rows: 4,
            pixel_width: 160,
            pixel_height: 80,
        },
        rows: (0..4)
            .map(|y| RowPatch {
                y,
                row: Row {
                    cells: Vec::new(),
                    stable_id: i64::from(y),
                    wrap: RowWrap::Hard,
                },
            })
            .collect(),
        cursor: Cursor {
            x: 8,
            y: 1,
            shape: 3,
            visible: true,
            blink: false,
        },
        title: "mosh renderer verification".into(),
        directory: Some("file:///tmp".into()),
        markers: vec![ShellMarker {
            row: 0,
            column: 0,
            kind: "Prompt".into(),
            status: None,
        }],
        reverse_video: false,
        prediction: PredictionContext {
            generation: 1,
            eligible: true,
            echo_enabled: true,
            alternate_screen: false,
        },
        resources,
    }
}

fn visible(term: &Terminal) -> Vec<tattoy_wezterm_term::Line> {
    let screen = term.screen();
    screen.lines_in_phys_range(screen.phys_row(0)..screen.phys_row(screen.physical_rows as i64))
}

fn printable(ch: char) -> InputEvent {
    InputEvent::Key(Key {
        code: KeyCode::Char(ch),
        modifiers: 0,
        phase: KeyPhase::Press,
        shifted: None,
        base: None,
        text: None,
    })
}

fn feed(decoder: &mut InputDecoder, bytes: &[u8]) -> Result<Vec<LocalEvent>> {
    let mut events = Vec::new();
    for chunk in bytes.chunks(MAX_INPUT_CHUNK) {
        let batch = decoder.feed(chunk, PasteAdmission::Capture, Instant::now())?;
        assert!(batch.len() <= MAX_INPUT_CHUNK + 1);
        events.extend(batch);
    }
    Ok(events)
}

fn verify_color_scheme_input() -> Result<()> {
    for chunks in [
        vec![b"\x1b[?997;1n".as_slice()],
        vec![b"\x1b[?997;".as_slice(), b"2n"],
    ] {
        let mut decoder = InputDecoder::new();
        let mut events = Vec::new();
        for chunk in chunks {
            events.extend(feed(&mut decoder, chunk)?);
        }
        assert!(
            events
                .iter()
                .any(|event| matches!(event, LocalEvent::ColorScheme(1 | 2)))
        );
        assert!(
            events
                .iter()
                .all(|event| !matches!(event, LocalEvent::Input(_)))
        );
    }
    Ok(())
}

fn verify_rxvt_input() -> Result<()> {
    let start = Instant::now();
    let deadline = start + Duration::from_millis(30);
    let named = |name: &str, modifiers| {
        InputEvent::Key(Key {
            code: KeyCode::Named(name.into()),
            modifiers,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None,
        })
    };
    let check_splits = |sequence: &[u8], key: Option<InputEvent>| -> Result<()> {
        let mut expected: Vec<_> = key.into_iter().map(LocalEvent::Input).collect();
        expected.extend([
            LocalEvent::Input(printable('|')),
            LocalEvent::Input(printable('x')),
        ]);
        for split in 0..=sequence.len() {
            let mut decoder = InputDecoder::new();
            let mut events = decoder.feed(&sequence[..split], PasteAdmission::Capture, start)?;
            let mut tail = sequence[split..].to_vec();
            tail.extend_from_slice(b"|x");
            events.extend(decoder.feed(
                &tail,
                PasteAdmission::Capture,
                deadline - Duration::from_nanos(1),
            )?);
            assert_eq!(events, expected, "rxvt {sequence:?}, split={split}");
            assert!(decoder.poll(deadline).is_empty());
        }
        Ok(())
    };
    for (sequence, name, modifiers) in [
        (b"\x1b[a".as_slice(), "Up", 1),
        (b"\x1b[b", "Down", 1),
        (b"\x1b[c", "Right", 1),
        (b"\x1b[d", "Left", 1),
        (b"\x1bOa", "Up", 4),
        (b"\x1bOb", "Down", 4),
        (b"\x1bOc", "Right", 4),
        (b"\x1bOd", "Left", 4),
    ] {
        check_splits(sequence, Some(named(name, modifiers)))?;
    }
    let numbered: &[([&[u8]; 3], &str)] = &[
        ([b"\x1b[1$", b"\x1b[1^", b"\x1b[1@"], "Home"),
        ([b"\x1b[2$", b"\x1b[2^", b"\x1b[2@"], "Insert"),
        ([b"\x1b[3$", b"\x1b[3^", b"\x1b[3@"], "Delete"),
        ([b"\x1b[4$", b"\x1b[4^", b"\x1b[4@"], "End"),
        ([b"\x1b[5$", b"\x1b[5^", b"\x1b[5@"], "PageUp"),
        ([b"\x1b[6$", b"\x1b[6^", b"\x1b[6@"], "PageDown"),
        ([b"\x1b[7$", b"\x1b[7^", b"\x1b[7@"], "Home"),
        ([b"\x1b[8$", b"\x1b[8^", b"\x1b[8@"], "End"),
        ([b"\x1b[11$", b"\x1b[11^", b"\x1b[11@"], "F1"),
        ([b"\x1b[12$", b"\x1b[12^", b"\x1b[12@"], "F2"),
        ([b"\x1b[13$", b"\x1b[13^", b"\x1b[13@"], "F3"),
        ([b"\x1b[14$", b"\x1b[14^", b"\x1b[14@"], "F4"),
        ([b"\x1b[15$", b"\x1b[15^", b"\x1b[15@"], "F5"),
        ([b"\x1b[17$", b"\x1b[17^", b"\x1b[17@"], "F6"),
        ([b"\x1b[18$", b"\x1b[18^", b"\x1b[18@"], "F7"),
        ([b"\x1b[19$", b"\x1b[19^", b"\x1b[19@"], "F8"),
        ([b"\x1b[20$", b"\x1b[20^", b"\x1b[20@"], "F9"),
        ([b"\x1b[21$", b"\x1b[21^", b"\x1b[21@"], "F10"),
        ([b"\x1b[23$", b"\x1b[23^", b"\x1b[23@"], "F11"),
        ([b"\x1b[24$", b"\x1b[24^", b"\x1b[24@"], "F12"),
        ([b"\x1b[25$", b"\x1b[25^", b"\x1b[25@"], "F13"),
        ([b"\x1b[26$", b"\x1b[26^", b"\x1b[26@"], "F14"),
        ([b"\x1b[28$", b"\x1b[28^", b"\x1b[28@"], "F15"),
        ([b"\x1b[29$", b"\x1b[29^", b"\x1b[29@"], "F16"),
        ([b"\x1b[31$", b"\x1b[31^", b"\x1b[31@"], "F17"),
        ([b"\x1b[32$", b"\x1b[32^", b"\x1b[32@"], "F18"),
        ([b"\x1b[33$", b"\x1b[33^", b"\x1b[33@"], "F19"),
        ([b"\x1b[34$", b"\x1b[34^", b"\x1b[34@"], "F20"),
    ];
    for (sequences, name) in numbered {
        for (sequence, modifiers) in sequences.iter().zip([1, 4, 5]) {
            check_splits(sequence, Some(named(name, modifiers)))?;
        }
    }
    for (sequence, name, modifiers) in [
        (b"\x1b[042~".as_slice(), "F21", 0),
        (b"\x1b[043~", "F22", 0),
        (b"\x1b[044~", "F23", 0),
        (b"\x1b[045~", "F24", 0),
        (b"\x1b[042;2~", "F21", 1),
        (b"\x1b[0003~", "Delete", 0),
    ] {
        check_splits(sequence, Some(named(name, modifiers)))?;
    }
    for sequence in [
        b"\x1b[4;1$y".as_slice(),
        b"\x1b[?4;1$y",
        b"\x1b[24;12R",
        b"\x1b[?1;2c",
        b"\x1b[1a",
        b"\x1bO1;5a",
        b"\x1b[03$y",
        b"\x1b[3;2$y",
        b"\x1b[35$y",
        b"\x1b[42$y",
        b"\x1b[42^",
        b"\x1b[42@",
        b"\x1b]777;\x1b[d\x1b[3$\x1e?\x1b\\",
        b"\x1bP\x1b[d\x1b[3$\x1e?\x1b\\",
        b"\x1b_\x1b[d\x1b[3$\x1e?\x1b\\",
    ] {
        check_splits(sequence, None)?;
    }
    check_splits(
        b"\x1b[200~\x1b[d\x1b[3$\x1e?\x1b[201~",
        Some(InputEvent::Paste("\x1b[d\x1b[3$\x1e?".into())),
    )?;
    for (prefix, tail) in [
        (b"\x1b[3".as_slice(), b"$|x".as_slice()),
        (b"\x1b[1", b"1$|x"),
        (b"\x1b[11", b"$|x"),
        (b"\x1b[23", b"$|x"),
        (b"\x1b[34", b"$|x"),
        (b"\x1b[3", b"^|x"),
        (b"\x1b[3", b"@|x"),
        (b"\x1b[3", b";1$y|x"),
        (b"\x1b[?3", b"$y|x"),
        (b"\x1b[4;", b"1$y|x"),
        (b"\x1b[35", b"$y|x"),
    ] {
        for arrived_at in [deadline, deadline + Duration::from_nanos(1)] {
            for poll_first in [false, true] {
                for split in 0..=tail.len() {
                    let mut decoder = InputDecoder::new();
                    assert!(
                        decoder
                            .feed(prefix, PasteAdmission::Capture, start)?
                            .is_empty()
                    );
                    let mut events = if poll_first {
                        decoder.poll(deadline)
                    } else {
                        Vec::new()
                    };
                    events.extend(decoder.feed(
                        &tail[..split],
                        PasteAdmission::Capture,
                        arrived_at,
                    )?);
                    events.extend(decoder.feed(
                        &tail[split..],
                        PasteAdmission::Capture,
                        arrived_at,
                    )?);
                    assert_eq!(
                        events,
                        vec![
                            LocalEvent::Rejected(InputRejection::SequenceTimeout),
                            LocalEvent::Input(printable('|')),
                            LocalEvent::Input(printable('x')),
                        ],
                        "late rxvt {prefix:?} {tail:?}, split={split}, poll={poll_first}"
                    );
                    assert!(decoder.poll(arrived_at).is_empty());
                }
            }
        }
    }
    for (sequence, legacy, kitty) in [
        (
            b"\x1b[d".as_slice(),
            b"\x1b[1;2D".as_slice(),
            b"\x1b[1;2:1D".as_slice(),
        ),
        (b"\x1bOa", b"\x1b[1;5A", b"\x1b[1;5:1A"),
        (b"\x1b[3$", b"\x1b[3;2~", b"\x1b[3;2:1~"),
        (b"\x1b[23$", b"\x1b[23;2~", b"\x1b[23;2:1~"),
        (b"\x1b[11^", b"\x1b[1;5P", b"\x1b[1;5:1P"),
        (b"\x1b[23@", b"\x1b[23;6~", b"\x1b[23;6:1~"),
    ] {
        let mut decoder = InputDecoder::new();
        let events = decoder.feed(sequence, PasteAdmission::Capture, start)?;
        let [LocalEvent::Input(event)] = events.as_slice() else {
            panic!("rxvt key was not decoded: {sequence:?}: {events:?}");
        };
        let mut terminal = TerminalModel::new(Size::default(), false)?;
        assert_eq!(terminal.encode_input(event)?, legacy, "{sequence:?}");
        terminal.advance(b"\x1b[>31u")?;
        assert_eq!(terminal.encode_input(event)?, kitty, "{sequence:?}");
    }
    Ok(())
}

fn verify_legacy_input() -> Result<()> {
    let start = Instant::now();
    let deadline = start + Duration::from_millis(30);
    for (prefix, code, modifiers) in [
        (b"\x1b".as_slice(), KeyCode::Named("Escape".into()), 0),
        (b"\x1b[".as_slice(), KeyCode::Char('['), 2),
        (b"\x1bO".as_slice(), KeyCode::Char('O'), 2),
    ] {
        let expected = LocalEvent::Input(InputEvent::Key(Key {
            code,
            modifiers,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None,
        }));
        let mut decoder = InputDecoder::new();
        assert!(
            decoder
                .feed(prefix, PasteAdmission::Capture, start)?
                .is_empty()
        );
        assert!(decoder.poll(deadline - Duration::from_nanos(1)).is_empty());
        assert_eq!(decoder.poll(deadline), vec![expected.clone()]);
        assert!(decoder.poll(deadline + Duration::from_secs(1)).is_empty());
        assert_eq!(
            decoder.feed(b"x", PasteAdmission::Capture, deadline)?,
            vec![LocalEvent::Input(printable('x'))]
        );
        let mut decoder = InputDecoder::new();
        assert!(
            decoder
                .feed(prefix, PasteAdmission::Capture, start)?
                .is_empty()
        );
        assert_eq!(
            decoder.feed(b"x", PasteAdmission::Capture, deadline)?,
            vec![expected, LocalEvent::Input(printable('x'))]
        );
    }
    for (sequence, name, legacy) in [
        (b"\x1b[[A".as_slice(), "F1", b"\x1bOP".as_slice()),
        (b"\x1b[[B", "F2", b"\x1bOQ"),
        (b"\x1b[[C", "F3", b"\x1bOR"),
        (b"\x1b[[D", "F4", b"\x1bOS"),
        (b"\x1b[[E", "F5", b"\x1b[15~"),
        (b"\x1b[42~", "F21", b"\x1b[42~"),
        (b"\x1b[43~", "F22", b"\x1b[43~"),
        (b"\x1b[44~", "F23", b"\x1b[44~"),
        (b"\x1b[45~", "F24", b"\x1b[45~"),
        (b"\x1b[E", "KeypadBegin", b"\x1b[E"),
        (b"\x1bOE", "KeypadBegin", b"\x1b[E"),
        (b"\x1bOX", "KeypadEqual", b"="),
    ] {
        let event = InputEvent::Key(Key {
            code: KeyCode::Named(name.into()),
            modifiers: 0,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None,
        });
        for split in 0..=sequence.len() {
            let mut decoder = InputDecoder::new();
            let mut events = decoder.feed(&sequence[..split], PasteAdmission::Capture, start)?;
            events.extend(decoder.feed(
                &sequence[split..],
                PasteAdmission::Capture,
                deadline - Duration::from_nanos(1),
            )?);
            assert_eq!(
                events,
                vec![LocalEvent::Input(event.clone())],
                "{sequence:?}, split={split}"
            );
            assert!(decoder.poll(deadline).is_empty());
        }
        let mut terminal = TerminalModel::new(Size::default(), false)?;
        assert_eq!(terminal.encode_input(&event)?, legacy, "{name}");
        if name == "KeypadEqual" {
            terminal.advance(b"\x1b=")?;
            assert_eq!(terminal.encode_input(&event)?, b"\x1bOX");
            terminal.advance(b"\x1b[>31u")?;
            assert_eq!(terminal.encode_input(&event)?, b"\x1b[57415;1:1u");
        }
    }
    for (sequence, event) in [
        ("中".as_bytes(), printable('中')),
        (
            b"\x1b[1;5A".as_slice(),
            InputEvent::Key(Key {
                code: KeyCode::Named("Up".into()),
                modifiers: 4,
                phase: KeyPhase::Press,
                shifted: None,
                base: None,
                text: None,
            }),
        ),
        (
            b"\x1b[97:65:113;7:2;233:769u",
            InputEvent::Key(Key {
                code: KeyCode::Char('a'),
                modifiers: 6,
                phase: KeyPhase::Repeat,
                shifted: Some('A'),
                base: Some('q'),
                text: Some("é\u{301}".into()),
            }),
        ),
    ] {
        for split in 0..=sequence.len() {
            let mut decoder = InputDecoder::new();
            let mut events = decoder.feed(&sequence[..split], PasteAdmission::Capture, start)?;
            events.extend(decoder.feed(
                &sequence[split..],
                PasteAdmission::Capture,
                deadline - Duration::from_nanos(1),
            )?);
            assert_eq!(
                events,
                vec![LocalEvent::Input(event.clone())],
                "{sequence:?}, split={split}"
            );
        }
    }
    for prefix in [b"\x1b[12;".as_slice(), b"\x1b[?1;", b"\x1bO1;", b"\x1b[["] {
        let mut decoder = InputDecoder::new();
        assert!(
            decoder
                .feed(prefix, PasteAdmission::Capture, start)?
                .is_empty()
        );
        assert_eq!(
            decoder.poll(deadline),
            vec![LocalEvent::Rejected(InputRejection::SequenceTimeout)]
        );
        assert!(decoder.poll(deadline + Duration::from_secs(1)).is_empty());
        for _ in 0..32 {
            assert!(
                decoder
                    .feed(&[b'1'; MAX_INPUT_CHUNK], PasteAdmission::Capture, deadline)?
                    .is_empty()
            );
        }
        assert!(
            decoder
                .feed(b"R", PasteAdmission::Capture, deadline)?
                .is_empty()
        );
        assert_eq!(
            decoder.feed(b"z", PasteAdmission::Capture, deadline)?,
            vec![LocalEvent::Input(printable('z'))]
        );
    }
    let mut slow = InputDecoder::new();
    for (bytes, millis) in [(b"\x1b".as_slice(), 0), (b"[", 10), (b"1", 20), (b"2;", 29)] {
        assert!(
            slow.feed(
                bytes,
                PasteAdmission::Capture,
                start + Duration::from_millis(millis)
            )?
            .is_empty()
        );
    }
    assert_eq!(
        slow.feed(b"A", PasteAdmission::Capture, deadline)?,
        vec![LocalEvent::Rejected(InputRejection::SequenceTimeout)]
    );
    for (suffix, expected) in [
        (b"?".as_slice(), EscapeAction::Help),
        (b".", EscapeAction::Detach),
        (b"q", EscapeAction::Close),
        (b"\x1a", EscapeAction::Suspend),
    ] {
        let mut decoder = InputDecoder::new();
        assert!(
            decoder
                .feed(b"\x1b[12;", PasteAdmission::Capture, start)?
                .is_empty()
        );
        assert_eq!(
            decoder.poll(deadline),
            vec![LocalEvent::Rejected(InputRejection::SequenceTimeout)]
        );
        let mut keys = vec![0x1e];
        keys.extend_from_slice(suffix);
        let mut escape = EscapeSequence::new();
        let actions: Vec<_> = decoder
            .feed(&keys, PasteAdmission::Capture, deadline)?
            .into_iter()
            .map(|event| {
                let LocalEvent::Input(event) = event else {
                    panic!("management key was not input")
                };
                escape.feed(event)
            })
            .collect();
        assert_eq!(actions, vec![EscapeAction::Send(Vec::new()), expected]);
    }
    let mut decoder = InputDecoder::new();
    assert!(
        decoder
            .feed(b"\x1b[12;", PasteAdmission::Capture, start)?
            .is_empty()
    );
    assert_eq!(
        decoder.poll(deadline),
        vec![LocalEvent::Rejected(InputRejection::SequenceTimeout)]
    );
    let mut escape = EscapeSequence::new();
    let actions: Vec<_> = decoder
        .feed(b"\x1b[94;5u\x1b[63u", PasteAdmission::Capture, deadline)?
        .into_iter()
        .map(|event| {
            let LocalEvent::Input(event) = event else {
                panic!("Kitty recovery was not input")
            };
            escape.feed(event)
        })
        .collect();
    assert_eq!(
        actions,
        vec![EscapeAction::Send(Vec::new()), EscapeAction::Help]
    );
    let mut maximal = InputDecoder::new();
    let mut partial = b"\x1b[".to_vec();
    partial.extend_from_slice(&vec![b'1'; 4094]);
    for chunk in partial.chunks(MAX_INPUT_CHUNK) {
        assert!(
            maximal
                .feed(chunk, PasteAdmission::Capture, start)?
                .is_empty()
        );
    }
    assert_eq!(
        maximal.poll(deadline),
        vec![LocalEvent::Rejected(InputRejection::SequenceTimeout)]
    );
    let mut limit = InputDecoder::new();
    for chunk in partial.chunks(MAX_INPUT_CHUNK) {
        assert!(
            limit
                .feed(chunk, PasteAdmission::Capture, start)?
                .is_empty()
        );
    }
    assert!(limit.feed(b"1", PasteAdmission::Capture, start).is_err());
    let mut capture = InputDecoder::new();
    assert!(
        capture
            .feed(b"\x1b", PasteAdmission::Capture, start)?
            .is_empty()
    );
    assert_eq!(
        capture
            .feed(&[b'a'; MAX_INPUT_CHUNK], PasteAdmission::Capture, deadline)?
            .len(),
        MAX_INPUT_CHUNK + 1
    );
    let mut utf8 = InputDecoder::new();
    assert!(
        utf8.feed(b"\x1b\xe4", PasteAdmission::Capture, start)?
            .is_empty()
    );
    assert_eq!(
        utf8.poll(deadline),
        vec![LocalEvent::Input(InputEvent::Key(Key {
            code: KeyCode::Named("Escape".into()),
            modifiers: 0,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None
        }))]
    );
    assert_eq!(
        utf8.feed(b"\xb8\xad", PasteAdmission::Capture, deadline)?,
        vec![LocalEvent::Input(printable('中'))]
    );
    for (prefix, terminator) in [
        (b"\x1b]777;\x1e?".as_slice(), b"\x1b\\".as_slice()),
        (b"\x1bP\x1e?", b"\x1b\\"),
        (b"\x1b_\x1e?", b"\x1b\\"),
    ] {
        let mut reply = InputDecoder::new();
        assert!(
            reply
                .feed(prefix, PasteAdmission::Capture, start)?
                .is_empty()
        );
        assert!(reply.poll(start + Duration::from_secs(1)).is_empty());
        assert!(
            reply
                .feed(
                    terminator,
                    PasteAdmission::Capture,
                    start + Duration::from_secs(1)
                )?
                .is_empty()
        );
    }
    let mut paste = InputDecoder::new();
    assert!(
        paste
            .feed(b"\x1b[200~\x1e?", PasteAdmission::Capture, start)?
            .is_empty()
    );
    assert!(paste.poll(start + Duration::from_secs(1)).is_empty());
    assert_eq!(
        paste.feed(
            b"\x1b[201~",
            PasteAdmission::Capture,
            start + Duration::from_secs(1)
        )?,
        vec![LocalEvent::Input(InputEvent::Paste("\x1e?".into()))]
    );
    let mut reply = InputDecoder::new();
    assert!(
        reply
            .feed(b"\x1b]52;c;YQ", PasteAdmission::Capture, start)?
            .is_empty()
    );
    assert!(reply.poll(start + Duration::from_secs(1)).is_empty());
    assert_eq!(
        reply.feed(
            b"==\x1b\\",
            PasteAdmission::Capture,
            start + Duration::from_secs(1)
        )?,
        vec![LocalEvent::Clipboard {
            selection: "c".into(),
            data: Some("a".into())
        }]
    );
    assert!(
        reply
            .feed(b"\x1b]10;rgb:ffff/8000/00", PasteAdmission::Capture, start)?
            .is_empty()
    );
    assert_eq!(
        reply.feed(b"00\x07\x1b]11;rgb:ab/CD/12\x1b\\\x1b]10;rgba:f/123/0/ffff\x07\x1b]11;rgb:10000/00/00\x07x", PasteAdmission::Capture, start)?,
        vec![
            LocalEvent::DefaultColor { foreground: true, rgb: [255, 128, 0] },
            LocalEvent::DefaultColor { foreground: false, rgb: [171, 205, 18] },
            LocalEvent::DefaultColor { foreground: true, rgb: [255, 18, 0] },
            LocalEvent::Input(printable('x')),
        ]
    );
    let mut x10 = InputDecoder::new();
    assert!(
        x10.feed(b"\x1b[M", PasteAdmission::Capture, start)?
            .is_empty()
    );
    let late = deadline + Duration::from_millis(1);
    let mut mouse = x10.poll(late);
    mouse.extend(x10.feed(&[32, 65, 66], PasteAdmission::Capture, late)?);
    assert_eq!(
        mouse,
        vec![LocalEvent::Input(InputEvent::Mouse(Mouse {
            x: 32,
            y: 33,
            pixel_x: 0,
            pixel_y: 0,
            modifiers: 0,
            kind: MouseKind::Press(0)
        }))]
    );
    assert!(feed(&mut InputDecoder::new(), b"\x1b[24;12R\x1b[?1;2c\x1b[4;1$y")?.is_empty());
    verify_rxvt_input()?;
    println!(
        "legacy input: absolute deadlines, late tails, Linux F1-F5, F21-F24, keypad, recovery and reply/paste boundaries verified"
    );
    Ok(())
}

fn verify_input() -> Result<()> {
    verify_legacy_input()?;
    let mut decoder = InputDecoder::new();
    let events = feed(
        &mut decoder,
        b"\x1b[97:65:113;7:2;233:769u\x1b[97;1:3u\x1b[1;5A\x1b[200~hello\n",
    )?;
    assert_eq!(
        events[0],
        LocalEvent::Input(InputEvent::Key(Key {
            code: KeyCode::Char('a'),
            modifiers: 6,
            phase: KeyPhase::Repeat,
            shifted: Some('A'),
            base: Some('q'),
            text: Some("é\u{301}".into())
        }))
    );
    assert!(matches!(
        &events[1],
        LocalEvent::Input(InputEvent::Key(Key {
            phase: KeyPhase::Release,
            ..
        }))
    ));
    assert_eq!(
        events[2],
        LocalEvent::Input(InputEvent::Key(Key {
            code: KeyCode::Named("Up".into()),
            modifiers: 4,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None
        }))
    );
    assert_eq!(events.len(), 3);
    assert!(feed(&mut decoder, b"world\x1b[20")?.is_empty());
    assert_eq!(
        feed(&mut decoder, b"1~")?,
        vec![LocalEvent::Input(InputEvent::Paste("hello\nworld".into()))]
    );
    assert!(feed(&mut decoder, &[0xf0, 0x9f])?.is_empty());
    assert_eq!(
        feed(&mut decoder, &[0x98, 0x83])?,
        vec![LocalEvent::Input(printable('😃'))]
    );
    let now = Instant::now();
    assert!(
        decoder
            .feed(b"\x1b", PasteAdmission::Capture, now)?
            .is_empty()
    );
    assert!(decoder.poll(now + Duration::from_millis(29)).is_empty());
    assert_eq!(
        decoder.poll(now + Duration::from_millis(30)),
        vec![LocalEvent::Input(InputEvent::Key(Key {
            code: KeyCode::Named("Escape".into()),
            modifiers: 0,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None
        }))]
    );
    let events = feed(
        &mut decoder,
        b"\x1b[<4;3;2M\x1b[<0;3;2m\x1b[I\x1b[O\x1b]52;c;aGVsbG8=\x1b\\",
    )?;
    assert_eq!(
        events[0],
        LocalEvent::Input(InputEvent::Mouse(Mouse {
            x: 2,
            y: 1,
            pixel_x: 0,
            pixel_y: 0,
            modifiers: 1,
            kind: MouseKind::Press(0)
        }))
    );
    assert_eq!(
        events[1],
        LocalEvent::Input(InputEvent::Mouse(Mouse {
            x: 2,
            y: 1,
            pixel_x: 0,
            pixel_y: 0,
            modifiers: 0,
            kind: MouseKind::Release(0)
        }))
    );
    assert_eq!(events[2], LocalEvent::Input(InputEvent::Focus(true)));
    assert_eq!(events[3], LocalEvent::Input(InputEvent::Focus(false)));
    assert_eq!(
        events[4],
        LocalEvent::Clipboard {
            selection: "c".into(),
            data: Some("hello".into())
        }
    );
    let i = Key {
        code: KeyCode::Char('i'),
        modifiers: 0,
        phase: KeyPhase::Press,
        shifted: None,
        base: None,
        text: Some("i".into()),
    };
    let escape = Key {
        code: KeyCode::Named("Escape".into()),
        text: None,
        ..i.clone()
    };
    let expected = vec![
        LocalEvent::Input(InputEvent::Key(i.clone())),
        LocalEvent::Input(InputEvent::Key(Key {
            phase: KeyPhase::Release,
            text: None,
            ..i
        })),
        LocalEvent::Input(InputEvent::Key(escape.clone())),
        LocalEvent::Input(InputEvent::Key(Key {
            phase: KeyPhase::Release,
            ..escape
        })),
    ];
    let mut ghostty = InputDecoder::new();
    assert!(feed(&mut ghostty, b"\x1b[105;")?.is_empty());
    let mut events = feed(&mut ghostty, b";105u\x1b[105;1:")?;
    events.extend(feed(&mut ghostty, b"3u\x1b[27u\x1b[27;1:3u")?);
    assert_eq!(events, expected);
    let mut legacy = TerminalModel::new(Size::default(), false)?;
    let mut kitty = TerminalModel::new(Size::default(), false)?;
    kitty.advance(b"\x1b[>31u")?;
    let mut legacy_bytes = Vec::new();
    let mut kitty_bytes = Vec::new();
    for event in &events {
        let LocalEvent::Input(event) = event else {
            unreachable!();
        };
        legacy_bytes.extend(legacy.encode_input(event)?);
        kitty_bytes.extend(kitty.encode_input(event)?);
    }
    assert_eq!(legacy_bytes, b"i\x1b");
    assert_eq!(
        kitty_bytes,
        b"\x1b[105;1:1;105u\x1b[105;1:3u\x1b[27;1:1u\x1b[27;1:3u"
    );
    assert_eq!(feed(&mut InputDecoder::new(), &kitty_bytes)?, expected);
    for (sequence, name, modifiers, phase) in [
        ("\x1bOA", "Up", 0, KeyPhase::Press),
        ("\x1b[1;1:1A", "Up", 0, KeyPhase::Press),
        ("\x1b[1;1:2A", "Up", 0, KeyPhase::Repeat),
        ("\x1b[1;1:3A", "Up", 0, KeyPhase::Release),
        ("\x1b[1;5:3D", "Left", 4, KeyPhase::Release),
        ("\x1b[3;2:3~", "Delete", 1, KeyPhase::Release),
        ("\x1b[15;1:2~", "F5", 0, KeyPhase::Repeat),
        ("\x1b[1;1:3R", "F3", 0, KeyPhase::Release),
        ("\x1b[1;1:3Z", "Tab", 1, KeyPhase::Release),
    ] {
        let mut decoder = InputDecoder::new();
        let split = sequence.len() - 2;
        assert!(feed(&mut decoder, &sequence.as_bytes()[..split])?.is_empty());
        assert_eq!(
            feed(&mut decoder, &sequence.as_bytes()[split..])?,
            vec![LocalEvent::Input(InputEvent::Key(Key {
                code: KeyCode::Named(name.into()),
                modifiers,
                phase,
                shifted: None,
                base: None,
                text: None,
            }))],
            "{sequence:?}"
        );
    }
    assert!(feed(&mut InputDecoder::new(), b"\x1b[4;1$y")?.is_empty());
    for invalid in [
        b"\x1b[97;0u".as_slice(),
        b"\x1b[97;257u".as_slice(),
        b"\x1b[97;1:4u".as_slice(),
        b"\x1b[1;257A".as_slice(),
        b"\x1b[1;1:4A".as_slice(),
    ] {
        assert!(feed(&mut InputDecoder::new(), invalid).is_err());
    }
    let mut functional = InputDecoder::new();
    let events = feed(&mut functional, b"\x1b[57399;1u\x1b[57428;1u\x1b[1;5R")?;
    assert!(
        matches!(&events[0], LocalEvent::Input(InputEvent::Key(Key { code: KeyCode::Named(name), .. })) if name == "Keypad0")
    );
    assert!(
        matches!(&events[1], LocalEvent::Input(InputEvent::Key(Key { code: KeyCode::Named(name), .. })) if name == "MediaPlay")
    );
    assert!(
        matches!(&events[2], LocalEvent::Input(InputEvent::Key(Key { code: KeyCode::Named(name), modifiers: 4, .. })) if name == "F3")
    );
    let events = feed(
        &mut functional,
        b"\x1b[<66;2;1M\x1b[<67;2;1M\x1b[<35;2;1M\x1b[<128;2;1M",
    )?;
    assert!(matches!(
        &events[0],
        LocalEvent::Input(InputEvent::Mouse(Mouse {
            kind: MouseKind::WheelHorizontal(1),
            ..
        }))
    ));
    assert!(matches!(
        &events[1],
        LocalEvent::Input(InputEvent::Mouse(Mouse {
            kind: MouseKind::WheelHorizontal(-1),
            ..
        }))
    ));
    assert!(matches!(
        &events[2],
        LocalEvent::Input(InputEvent::Mouse(Mouse {
            kind: MouseKind::Move,
            ..
        }))
    ));
    assert_eq!(
        events.len(),
        3,
        "unsupported extra mouse buttons must not become left clicks"
    );
    assert!(
        InputDecoder::new()
            .feed(
                &[b'a'; MAX_INPUT_CHUNK + 1],
                PasteAdmission::Capture,
                Instant::now()
            )
            .is_err()
    );
    let mut maximal = InputDecoder::new();
    assert!(feed(&mut maximal, b"\x1b[200~")?.is_empty());
    assert!(feed(&mut maximal, &vec![b'a'; MAX_PENDING_INPUT / 2])?.is_empty());
    let mut tail = b"\x1b[201~".to_vec();
    tail.extend_from_slice(&[b'z'; MAX_INPUT_CHUNK - 6]);
    let events = maximal.feed(&tail, PasteAdmission::Capture, Instant::now())?;
    assert_eq!(events.len(), MAX_INPUT_CHUNK - 5);
    assert_eq!(
        events[0],
        LocalEvent::Input(InputEvent::Paste("a".repeat(MAX_PENDING_INPUT / 2)))
    );
    assert_eq!(events[1], LocalEvent::Input(printable('z')));
    for split in 0..=6 {
        let mut bounded = InputDecoder::new();
        assert!(feed(&mut bounded, b"\x1b[200~")?.is_empty());
        assert_eq!(
            feed(&mut bounded, &vec![b'a'; MAX_PENDING_INPUT / 2 + 1])?,
            vec![LocalEvent::Rejected(InputRejection::PasteTooLarge)]
        );
        assert!(
            feed(&mut bounded, b"\x1e.\x1eq\x1e?\x1e\x1a")?.is_empty(),
            "discarded paste must not execute management keys"
        );
        assert!(feed(&mut bounded, &b"\x1b[201~"[..split])?.is_empty());
        assert!(feed(&mut bounded, &b"\x1b[201~"[split..])?.is_empty());
        let mut escape = EscapeSequence::new();
        let mut local = Vec::new();
        for event in feed(&mut bounded, b"\x1e?\x1e.")? {
            if let LocalEvent::Input(event) = event {
                local.push(escape.feed(event));
            }
        }
        assert_eq!(
            local,
            vec![
                EscapeAction::Send(Vec::new()),
                EscapeAction::Help,
                EscapeAction::Send(Vec::new()),
                EscapeAction::Detach
            ]
        );
    }
    let mut interrupted = InputDecoder::new();
    assert!(feed(&mut interrupted, b"\x1b[200~held")?.is_empty());
    assert!(interrupted.discard_active_paste());
    assert!(!interrupted.discard_active_paste());
    assert!(feed(&mut interrupted, b"tail\x1e.\x1b[201~")?.is_empty());
    assert!(
        interrupted
            .feed(
                b"\x1b[200~\x1eq\x1b[201~",
                PasteAdmission::Discard,
                Instant::now()
            )?
            .is_empty()
    );
    assert_eq!(
        feed(&mut interrupted, b"\x1b[200~\xff\x1b[201~")?,
        vec![LocalEvent::Rejected(InputRejection::InvalidPaste)]
    );
    assert_eq!(
        feed(&mut interrupted, b"\x1b[200~\x1e.\x1b[201~")?,
        vec![LocalEvent::Input(InputEvent::Paste("\x1e.".into()))]
    );
    let mut fragmented = InputDecoder::new();
    assert!(feed(&mut fragmented, &[0xf0, 0x9f])?.is_empty());
    let mut completing = vec![0x98, 0x83];
    completing.extend_from_slice(&[b'a'; MAX_INPUT_CHUNK - 2]);
    assert_eq!(
        fragmented
            .feed(&completing, PasteAdmission::Capture, Instant::now())?
            .len(),
        MAX_INPUT_CHUNK - 1
    );
    println!(
        "input: kitty phases/alternates/text, legacy keys, fragmented UTF-8/paste, mouse/focus, clipboard and bounds verified"
    );
    Ok(())
}

fn verify_render(graphics: Graphics) -> Result<()> {
    let rgba = vec![255, 0, 0, 255];
    let digest = resource_digest(1, 1, &rgba);
    let image = Resource {
        meta: ResourceMeta {
            digest,
            width: 1,
            height: 1,
            bytes: 4,
        },
        rgba: rgba.into(),
    };
    let mut resources = BTreeMap::new();
    resources.insert(digest, image.clone());
    let mut first = frame(1, None, vec![image.meta.clone()]);
    let mut red = cell(0, "R", 1);
    red.style.fg = Color::Rgb([12, 34, 56]);
    red.style.underline = 3;
    red.style.underline_color = Color::Rgb([200, 100, 50]);
    let mut link = cell(1, "L", 1);
    link.style.hyperlink = Some(Hyperlink {
        params: "id=verify".into(),
        url: "https://example.com/path".into(),
    });
    first.rows[0].row.cells = vec![
        red,
        link,
        cell(2, "e\u{301}", 1),
        cell(3, "中", 2),
        cell(5, "😃", 2),
    ];
    let mut tile = cell(0, " ", 1);
    tile.images.push(ImageTile {
        resource: digest,
        source: [0, 0, 1, 1],
        padding: [0; 4],
        z: 1,
        placement: 9,
    });
    first.rows[2].row.cells.push(tile);
    let mut display = Display::new(Vec::new(), graphics, PredictionPolicy::Adaptive, VIEWPORT)?;
    display.set_epoch(1)?;
    assert!(display.install(&first, &resources)?);
    assert_eq!(display.screen().unwrap().rows[0], first.rows[0].row);
    display.predict(1, &printable('X'))?;
    let mut second = frame(2, Some(1), vec![image.meta.clone()]);
    second.echo_through = 1;
    second.rows = vec![RowPatch {
        y: 1,
        row: Row {
            cells: vec![cell(8, "Y", 1)],
            stable_id: 1,
            wrap: RowWrap::Hard,
        },
    }];
    assert!(display.install(&second, &resources)?);
    assert!(!display.install(&first, &resources)?);
    let effect = Effect {
        id: 1,
        after: 2,
        kind: EffectKind::ClipboardRead {
            query: 7,
            selection: "c".into(),
        },
    };
    assert_eq!(
        display.apply_effect(&effect, false)?,
        Some(InputEvent::QueryResult {
            query: 7,
            data: None
        })
    );
    assert_eq!(display.apply_effect(&effect, false)?, None);
    let write = Effect {
        id: 2,
        after: 2,
        kind: EffectKind::ClipboardWrite {
            selection: "c".into(),
            data: "hello".into(),
        },
    };
    display.apply_effect(&write, false)?;
    let mut invalid = second;
    invalid.revision = 3;
    invalid.base = Some(2);
    invalid.rows[0].row.cells[0].text = "\x1b[2J".into();
    assert!(display.install(&invalid, &resources).is_err());
    let (cached, output) = display.into_cached();
    assert!(
        output
            .windows(b"\x1b]52;c;aGVsbG8=\x1b\\".len())
            .any(|bytes| bytes == b"\x1b]52;c;aGVsbG8=\x1b\\")
    );
    let mut display = cached.bind(Vec::new());
    display.redraw_cached(Size {
        cols: 4,
        rows: 2,
        ..first.size
    })?;
    assert_eq!(display.screen().unwrap().size, first.size);
    let (cached, _) = display.into_cached();
    let mut display = cached.bind(Vec::new());
    display.redraw_cached(first.size)?;
    assert_eq!(display.revision(), 2);
    assert_eq!(display.effects_applied(), 2);
    assert_eq!(display.apply_effect(&write, false)?, None);
    let redraw = display.into_inner();
    assert!(!redraw.windows(5).any(|bytes| bytes == b"\x1b]52;"));
    assert!(!redraw.windows(6).any(|bytes| bytes == b"\x1b]133;"));
    assert!(redraw.windows(4).any(|bytes| bytes == b"\x1b]2;"));
    assert!(redraw.windows(4).any(|bytes| bytes == b"\x1b]7;"));
    let mut term = terminal();
    term.advance_bytes(b"\x1b[?7l");
    term.advance_bytes(&redraw);
    let lines = visible(&term);
    let cells: Vec<_> = lines[0].visible_cells().collect();
    assert_eq!(cells[0].str(), "R");
    match cells[0].attrs().foreground() {
        tattoy_wezterm_term::color::ColorAttribute::TrueColorWithDefaultFallback(color) => {
            assert_eq!(color.to_srgb_u8(), (12, 34, 56, 255));
        }
        other => panic!("unexpected foreground {other:?}"),
    }
    assert_eq!(
        cells[0].attrs().underline(),
        tattoy_wezterm_term::Underline::Curly
    );
    assert_eq!(
        cells[1].attrs().hyperlink().unwrap().uri(),
        "https://example.com/path"
    );
    assert_eq!(
        cells[1]
            .attrs()
            .hyperlink()
            .unwrap()
            .params()
            .get("id")
            .map(String::as_str),
        Some("verify")
    );
    assert_eq!(cells[2].str(), "e\u{301}");
    assert_eq!(cells[3].str(), "中");
    assert_eq!(
        lines[1]
            .visible_cells()
            .find(|cell| cell.cell_index() == 8)
            .unwrap()
            .str(),
        "Y"
    );
    if graphics != Graphics::None {
        let images = lines[2]
            .visible_cells()
            .next()
            .unwrap()
            .attrs()
            .images()
            .unwrap();
        assert_eq!(images[0].image_data().data().dimensions()?, (10, 20));
        let decoded = images[0].image_data().data().clone().decode();
        match decoded {
            tattoy_wezterm_term::image::ImageDataType::Rgba8 { data, .. } => {
                assert!(
                    data.as_chunks::<4>()
                        .0
                        .iter()
                        .all(|pixel| *pixel == [255, 0, 0, 255])
                );
            }
            other => panic!("expected static RGBA image, got {other:?}"),
        }
    }
    println!(
        "renderer {graphics:?}: graphemes, true color, underline, hyperlink parameters, effects and prediction rollback verified through terminal core"
    );
    Ok(())
}

#[derive(Clone, Default)]
struct Capture(Arc<Mutex<Vec<u8>>>);

impl Write for Capture {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(bytes);
        Ok(bytes.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn verify_prediction_modes() -> Result<()> {
    let capture = Capture::default();
    let mut display = Display::new(
        capture.clone(),
        Graphics::None,
        PredictionPolicy::Adaptive,
        VIEWPORT,
    )?;
    display.set_epoch(1)?;
    let mut current = frame(1, None, Vec::new());
    current.prediction.echo_enabled = false;
    current.prediction.alternate_screen = true;
    assert!(display.install(&current, &BTreeMap::new())?);
    for (index, text) in ['a', 'b', 'c'].into_iter().enumerate() {
        let before = capture.0.lock().unwrap().len();
        display.predict(index as u64 + 1, &printable(text))?;
        assert_eq!(
            capture.0.lock().unwrap().len(),
            before,
            "unlearned no-echo input must not be predicted"
        );
        current.base = Some(current.revision);
        current.revision += 1;
        current.echo_through = index as u64 + 1;
        current.cursor.x += 1;
        current.rows = vec![RowPatch {
            y: 1,
            row: Row {
                cells: ['a', 'b', 'c'][..=index]
                    .iter()
                    .enumerate()
                    .map(|(x, ch)| cell(x as u16 + 8, &ch.to_string(), 1))
                    .collect(),
                stable_id: 1,
                wrap: RowWrap::Hard,
            },
        }];
        assert!(display.install(&current, &BTreeMap::new())?);
    }
    let before = capture.0.lock().unwrap().len();
    display.predict(4, &printable('d'))?;
    assert!(
        capture.0.lock().unwrap().len() > before,
        "learned alternate-screen echo may be predicted"
    );
    current.base = Some(current.revision);
    current.revision += 1;
    current.echo_through = 4;
    current.prediction.generation += 1;
    assert!(display.install(&current, &BTreeMap::new())?);
    let mut term = terminal();
    term.advance_bytes(&*capture.0.lock().unwrap());
    let lines = visible(&term);
    assert_eq!(
        lines[1]
            .visible_cells()
            .find(|cell| cell.cell_index() == 11)
            .unwrap()
            .str(),
        " "
    );
    let before = capture.0.lock().unwrap().len();
    display.predict(5, &printable('S'))?;
    assert_eq!(
        capture.0.lock().unwrap().len(),
        before,
        "mode change must discard learned prediction eligibility"
    );
    println!(
        "prediction: no-echo suppression, learned TUI echo, and mode-change rollback verified"
    );
    Ok(())
}

fn learned_prediction() -> Result<(Display<Capture>, Capture, Frame)> {
    let capture = Capture::default();
    let mut display = Display::new(
        capture.clone(),
        Graphics::None,
        PredictionPolicy::Adaptive,
        VIEWPORT,
    )?;
    display.set_epoch(1)?;
    let mut current = frame(1, None, Vec::new());
    current.prediction.echo_enabled = false;
    assert!(display.install(&current, &BTreeMap::new())?);
    for (index, glyph) in ['a', 'b', 'c'].into_iter().enumerate() {
        display.predict(index as u64 + 1, &printable(glyph))?;
        current.base = Some(current.revision);
        current.revision += 1;
        current.echo_through = index as u64 + 1;
        current.rows[1]
            .row
            .cells
            .push(cell(8 + index as u16, &glyph.to_string(), 1));
        current.cursor.x += 1;
        assert!(display.install(&current, &BTreeMap::new())?);
    }
    let before = capture.0.lock().unwrap().len();
    display.predict(4, &printable('d'))?;
    assert!(
        capture.0.lock().unwrap().len() > before,
        "three real echoes must enable prediction"
    );
    Ok((display, capture, current))
}

fn verify_cached_redraw() -> Result<()> {
    let (mut display, capture, current) = learned_prediction()?;
    let canonical = display.screen().unwrap().clone();
    let before = capture.0.lock().unwrap().len();
    display.redraw_cached(current.size)?;
    let redraw = capture.0.lock().unwrap()[before..].to_vec();
    assert_eq!(
        redraw
            .windows(4)
            .filter(|bytes| *bytes == b"\x1b[2J")
            .count(),
        1
    );
    assert_eq!(display.screen().unwrap().rows, canonical.rows);
    assert_eq!(display.screen().unwrap().size, canonical.size);
    assert_eq!(display.screen().unwrap().cursor, canonical.cursor);
    assert_eq!(display.epoch(), 1);
    assert_eq!(display.revision(), current.revision);
    assert_eq!(display.installed_echo_through(), Some(3));
    let mut term = terminal();
    term.advance_bytes(&*capture.0.lock().unwrap());
    assert_eq!(visible(&term)[1].get_cell(11).unwrap().str(), " ");
    assert_eq!((term.cursor_pos().x, term.cursor_pos().y), (11, 1));
    let before = capture.0.lock().unwrap().len();
    display.predict(5, &printable('S'))?;
    assert_eq!(capture.0.lock().unwrap().len(), before);
    println!(
        "direct cached redraw cleared active prediction and confidence; full redraw bytes={}",
        redraw.len()
    );

    for graphics in [Graphics::Kitty, Graphics::Sixel] {
        let capture = Capture::default();
        let mut display = Display::new(
            capture.clone(),
            graphics,
            PredictionPolicy::Adaptive,
            VIEWPORT,
        )?;
        display.set_epoch(1)?;
        let rgba = vec![255, 0, 0, 255];
        let digest = resource_digest(1, 1, &rgba);
        let resource = Resource {
            meta: ResourceMeta {
                digest,
                width: 1,
                height: 1,
                bytes: 4,
            },
            rgba: rgba.into(),
        };
        let mut current = frame(1, None, vec![resource.meta.clone()]);
        let mut tile = cell(0, " ", 1);
        tile.images.push(ImageTile {
            resource: digest,
            source: [0, 0, 1, 1],
            padding: [0; 4],
            z: 1,
            placement: 1,
        });
        current.rows[2].row.cells.push(tile);
        let resources = BTreeMap::from([(digest, resource)]);
        assert!(display.install(&current, &resources)?);
        for (id, kind) in [
            EffectKind::Bell,
            EffectKind::ClipboardWrite {
                selection: "c".into(),
                data: "redraw".into(),
            },
            EffectKind::Notification {
                title: "redraw".into(),
                body: "once".into(),
            },
        ]
        .into_iter()
        .enumerate()
        {
            display.apply_effect(
                &Effect {
                    id: id as u64 + 1,
                    after: 1,
                    kind,
                },
                false,
            )?;
        }
        display.predict(1, &printable('X'))?;
        let canonical = display.screen().unwrap().clone();
        let before = capture.0.lock().unwrap().len();
        display.redraw_cached(current.size)?;
        let redraw = capture.0.lock().unwrap()[before..].to_vec();
        for forbidden in [b"\x07".as_slice(), b"\x1b]52;", b"\x1b]777;", b"\x1b]133;"] {
            assert!(
                !redraw
                    .windows(forbidden.len())
                    .any(|bytes| bytes == forbidden)
            );
        }
        assert!(redraw.windows(4).any(|bytes| bytes == b"\x1b]2;"));
        assert!(redraw.windows(4).any(|bytes| bytes == b"\x1b]7;"));
        assert_eq!(display.screen().unwrap().rows, canonical.rows);
        assert_eq!(display.screen().unwrap().size, canonical.size);
        assert_eq!(display.screen().unwrap().cursor, canonical.cursor);
        assert_eq!(display.effects_applied(), 3);
        assert_eq!(display.installed_echo_through(), Some(0));
        let mut term = terminal();
        term.advance_bytes(&redraw);
        let lines = visible(&term);
        assert_eq!(
            lines[1]
                .get_cell(8)
                .map(|cell| cell.str().to_owned())
                .unwrap_or_else(|| " ".into()),
            " "
        );
        let image = &lines[2].get_cell(0).unwrap().attrs().images().unwrap()[0];
        assert_eq!(image.image_data().data().dimensions()?, (10, 20));
        match image.image_data().data().clone().decode() {
            tattoy_wezterm_term::image::ImageDataType::Rgba8 { data, .. } => assert!(
                data.as_chunks::<4>()
                    .0
                    .iter()
                    .all(|pixel| *pixel == [255, 0, 0, 255])
            ),
            other => panic!("unexpected cached image {other:?}"),
        }
        assert_eq!((term.cursor_pos().x, term.cursor_pos().y), (8, 1));
        println!(
            "direct cached {graphics:?} redraw restored image and cursor without effects; bytes={}",
            redraw.len()
        );
    }

    let capture = Capture::default();
    let mut display = Display::new(
        capture.clone(),
        Graphics::None,
        PredictionPolicy::Never,
        VIEWPORT,
    )?;
    display.write_status("Connecting.")?;
    let before = capture.0.lock().unwrap().len();
    display.redraw_cached(Size::default())?;
    let redraw = capture.0.lock().unwrap()[before..].to_vec();
    assert!(!redraw.windows(4).any(|bytes| bytes == b"\x1b[2J"));
    assert!(display.screen().is_none());
    assert_eq!(display.revision(), 0);
    let mut term = terminal();
    term.advance_bytes(&redraw);
    assert_eq!(visible(&term)[0].get_cell(0).unwrap().str(), "C");
    Ok(())
}

fn verify_redraw_transcript(arguments: &[String]) -> Result<()> {
    anyhow::ensure!(
        arguments.len() == 2 || arguments.len() == 5,
        "expected transcript, fixed|broken, optional columns rows resize-offset"
    );
    let bytes = std::fs::read(&arguments[0])?;
    let fixed = match arguments[1].as_str() {
        "fixed" => true,
        "broken" => false,
        _ => anyhow::bail!("expected fixed or broken transcript"),
    };
    let size = TerminalSize {
        rows: 24,
        cols: 80,
        pixel_width: 800,
        pixel_height: 480,
        dpi: 96,
    };
    let mut term = Terminal::new(
        size,
        Arc::new(Config),
        "mosh-redraw-replay",
        "0",
        Box::new(io::sink()),
    );
    if arguments.len() == 5 {
        let cols = arguments[2].parse()?;
        let rows = arguments[3].parse()?;
        let offset: usize = arguments[4].parse()?;
        anyhow::ensure!(offset <= bytes.len(), "resize offset outside transcript");
        term.advance_bytes(&bytes[..offset]);
        term.resize(TerminalSize {
            cols,
            rows,
            pixel_width: cols * 10,
            pixel_height: rows * 20,
            ..size
        });
        term.advance_bytes(&bytes[offset..]);
    } else {
        term.advance_bytes(&bytes);
    }
    let lines = visible(&term);
    let expected = if fixed { "REDRAW_BASE" } else { "BROKEN!!!!!" };
    for (x, glyph) in expected.chars().enumerate() {
        let cell = lines[3].get_cell(x).unwrap();
        assert_eq!(cell.str(), glyph.to_string());
        let expected_fg = if fixed {
            (11, 22, 33, 255)
        } else {
            (99, 88, 77, 255)
        };
        match cell.attrs().foreground() {
            tattoy_wezterm_term::color::ColorAttribute::TrueColorWithDefaultFallback(color) => {
                assert_eq!(color.to_srgb_u8(), expected_fg)
            }
            other => panic!("unexpected redraw foreground {other:?}"),
        }
        if fixed {
            match cell.attrs().background() {
                tattoy_wezterm_term::color::ColorAttribute::TrueColorWithDefaultFallback(color) => {
                    assert_eq!(color.to_srgb_u8(), (44, 55, 66, 255))
                }
                other => panic!("unexpected redraw background {other:?}"),
            }
        }
    }
    let image_cell = lines[5].get_cell(2).unwrap();
    let images = image_cell.attrs().images();
    if fixed {
        let image = &images.unwrap()[0];
        assert_eq!(image.image_data().data().dimensions()?, (10, 20));
        match image.image_data().data().clone().decode() {
            tattoy_wezterm_term::image::ImageDataType::Rgba8 { data, .. } => assert!(
                data.as_chunks::<4>()
                    .0
                    .iter()
                    .all(|pixel| *pixel == [255, 0, 0, 255])
            ),
            other => panic!("unexpected replay image {other:?}"),
        }
    } else {
        assert!(images.is_none_or(|images| images.is_empty()));
    }
    assert_eq!((term.cursor_pos().x, term.cursor_pos().y), (5, 8));
    println!(
        "redraw transcript: exact cells, style, cursor and image fixed={fixed}; native visual unverified"
    );
    Ok(())
}

fn verify_prediction_boundaries() -> Result<()> {
    let capture = Capture::default();
    let mut display = Display::new(
        capture.clone(),
        Graphics::None,
        PredictionPolicy::Adaptive,
        VIEWPORT,
    )?;
    display.set_epoch(1)?;
    let mut current = frame(1, None, Vec::new());
    current.prediction.echo_enabled = false;
    current.rows[1].row.cells.push(cell(8, "a", 1));
    assert!(display.install(&current, &BTreeMap::new())?);
    for seq in 1..=4 {
        let before = capture.0.lock().unwrap().len();
        display.predict(seq, &printable('a'))?;
        assert_eq!(
            capture.0.lock().unwrap().len(),
            before,
            "pre-existing glyphs must not teach echo"
        );
        current.base = Some(current.revision);
        current.revision += 1;
        current.echo_through = seq;
        current.rows[1].row.cells[0].style.flags ^= 1;
        assert!(display.install(&current, &BTreeMap::new())?);
    }
    display.predict(5, &printable('a'))?;
    display.predict(6, &printable('b'))?;
    current.base = Some(current.revision);
    current.revision += 1;
    current.echo_through = 6;
    current.rows[1].row.cells.push(cell(9, "b", 1));
    current.cursor.x = 10;
    assert!(display.install(&current, &BTreeMap::new())?);
    for (seq, glyph) in [(7, 'c'), (8, 'd')] {
        let before = capture.0.lock().unwrap().len();
        display.predict(seq, &printable(glyph))?;
        assert_eq!(capture.0.lock().unwrap().len(), before);
        current.base = Some(current.revision);
        current.revision += 1;
        current.echo_through = seq;
        current.rows[1]
            .row
            .cells
            .push(cell(current.cursor.x, &glyph.to_string(), 1));
        current.cursor.x += 1;
        assert!(display.install(&current, &BTreeMap::new())?);
    }
    let before = capture.0.lock().unwrap().len();
    display.predict(9, &printable('e'))?;
    assert!(
        capture.0.lock().unwrap().len() > before,
        "a pre-existing match must preserve later learnable tokens"
    );

    let mut ctrl = printable('x');
    if let InputEvent::Key(key) = &mut ctrl {
        key.modifiers = 4;
    }
    let controls = ["Enter", "Escape", "Up", "Down"].map(|name| {
        InputEvent::Key(Key {
            code: KeyCode::Named(name.into()),
            modifiers: 0,
            phase: KeyPhase::Press,
            shifted: None,
            base: None,
            text: None,
        })
    });
    for control in
        controls
            .into_iter()
            .chain([ctrl, printable('\n'), InputEvent::Paste("secret".into())])
    {
        let (mut display, capture, _) = learned_prediction()?;
        display.predict(5, &control)?;
        let mut term = terminal();
        term.advance_bytes(&*capture.0.lock().unwrap());
        assert_eq!(
            visible(&term)[1]
                .visible_cells()
                .find(|c| c.cell_index() == 11)
                .unwrap()
                .str(),
            " ",
            "control must remove visible overlay"
        );
        let before = capture.0.lock().unwrap().len();
        display.predict(6, &printable('S'))?;
        assert_eq!(
            capture.0.lock().unwrap().len(),
            before,
            "control must discard learned no-echo confidence: {control:?}"
        );
    }
    let (mut display, capture, mut current) = learned_prediction()?;
    display.set_epoch(2)?;
    let mut term = terminal();
    term.advance_bytes(&*capture.0.lock().unwrap());
    assert_eq!(
        visible(&term)[1]
            .visible_cells()
            .find(|c| c.cell_index() == 11)
            .unwrap()
            .str(),
        " ",
        "session epoch must roll back visible guesses immediately"
    );
    current.epoch = 2;
    current.base = None;
    current.revision += 1;
    current.echo_through = 4;
    assert!(display.install(&current, &BTreeMap::new())?);
    let before = capture.0.lock().unwrap().len();
    display.predict(5, &printable('S'))?;
    assert_eq!(
        capture.0.lock().unwrap().len(),
        before,
        "new session epoch cannot reuse old learning"
    );

    let capture = Capture::default();
    let mut display = Display::new(
        capture.clone(),
        Graphics::None,
        PredictionPolicy::Never,
        VIEWPORT,
    )?;
    display.set_epoch(1)?;
    assert!(display.install(&frame(1, None, Vec::new()), &BTreeMap::new())?);
    let before = capture.0.lock().unwrap().len();
    display.predict(1, &printable('S'))?;
    assert_eq!(
        capture.0.lock().unwrap().len(),
        before,
        "never policy must suppress even PTY echo predictions"
    );
    println!(
        "prediction: pre-existing glyphs, real glyph transitions, control rollback, session epoch and never policy verified"
    );
    Ok(())
}

fn verify_prediction_epoch_context() -> Result<()> {
    for policy in [PredictionPolicy::Adaptive, PredictionPolicy::Conservative] {
        let capture = Capture::default();
        let mut display = Display::new(capture.clone(), Graphics::None, policy, VIEWPORT)?;
        display.set_epoch(1)?;
        let mut current = frame(1, None, Vec::new());
        assert!(display.install(&current, &BTreeMap::new())?);
        display.predict(1, &printable('P'))?;
        display.set_epoch(2)?;
        let before = capture.0.lock().unwrap().len();
        display.predict(2, &printable('S'))?;
        assert_eq!(
            capture.0.lock().unwrap().len(),
            before,
            "cached ECHO must not expose input before the new epoch's first frame: {policy:?}"
        );
        current.epoch = 2;
        current.revision += 1;
        current.prediction.generation += 1;
        current.echo_through = 2;
        assert!(display.install(&current, &BTreeMap::new())?);
        let before = capture.0.lock().unwrap().len();
        display.predict(3, &printable('N'))?;
        assert!(
            capture.0.lock().unwrap()[before..]
                .windows(b"\x1b[0;4mN".len())
                .any(|bytes| bytes == b"\x1b[0;4mN"),
            "a confirmed ECHO frame must restore prediction: {policy:?}"
        );

        let capture = Capture::default();
        let mut display = Display::new(capture.clone(), Graphics::None, policy, VIEWPORT)?;
        display.set_epoch(1)?;
        let mut current = frame(1, None, Vec::new());
        current.prediction.echo_enabled = false;
        assert!(display.install(&current, &BTreeMap::new())?);
        display.set_epoch(2)?;
        for (seq, glyph) in [(1, 'a'), (2, 'b'), (3, 'c')] {
            display.predict(seq, &printable(glyph))?;
        }
        current.epoch = 2;
        current.revision += 1;
        current.prediction.generation += 1;
        current.echo_through = 3;
        current.rows[1].row.cells = ['a', 'b', 'c']
            .into_iter()
            .enumerate()
            .map(|(index, glyph)| cell(8 + index as u16, &glyph.to_string(), 1))
            .collect();
        current.cursor.x = 11;
        assert!(display.install(&current, &BTreeMap::new())?);
        let before = capture.0.lock().unwrap().len();
        display.predict(4, &printable('S'))?;
        assert_eq!(
            capture.0.lock().unwrap().len(),
            before,
            "input before the first frame must not teach a new remote stamp: {policy:?}"
        );
        display.predict(5, &printable('\n'))?;
        for (seq, glyph) in [(6, 'd'), (7, 'e'), (8, 'f')] {
            display.predict(seq, &printable(glyph))?;
            current.base = Some(current.revision);
            current.revision += 1;
            current.echo_through = seq;
            current.rows[1]
                .row
                .cells
                .push(cell(current.cursor.x, &glyph.to_string(), 1));
            current.cursor.x += 1;
            assert!(display.install(&current, &BTreeMap::new())?);
        }
        let before = capture.0.lock().unwrap().len();
        display.predict(9, &printable('N'))?;
        if policy == PredictionPolicy::Adaptive {
            assert!(
                capture.0.lock().unwrap()[before..]
                    .windows(b"\x1b[0;4mN".len())
                    .any(|bytes| bytes == b"\x1b[0;4mN"),
                "the confirmed new epoch must still learn real noecho replies"
            );
        } else {
            assert_eq!(capture.0.lock().unwrap().len(), before);
        }
        current.base = Some(current.revision);
        current.revision += 1;
        current.prediction.echo_enabled = true;
        assert!(display.install(&current, &BTreeMap::new())?);
        let before = capture.0.lock().unwrap().len();
        display.predict(10, &printable('T'))?;
        assert!(
            capture.0.lock().unwrap()[before..]
                .windows(b"\x1b[0;4mT".len())
                .any(|bytes| bytes == b"\x1b[0;4mT"),
            "prediction must resume after a confirmed ECHO transition: {policy:?}"
        );
    }
    println!(
        "prediction: attachment context gates cached ECHO and learning without disabling confirmed prediction"
    );
    Ok(())
}

fn verify_lifecycle() -> Result<()> {
    let rgba = vec![0, 0, 255, 255];
    let digest = resource_digest(1, 1, &rgba);
    let resource = Resource {
        meta: ResourceMeta {
            digest,
            width: 1,
            height: 1,
            bytes: 4,
        },
        rgba: rgba.into(),
    };
    let resources = BTreeMap::from([(digest, resource.clone())]);
    let mut initial = frame(1, None, vec![resource.meta]);
    let mut tile = cell(0, " ", 1);
    tile.images.push(ImageTile {
        resource: digest,
        source: [0, 0, 1, 1],
        padding: [0; 4],
        z: 1,
        placement: 1,
    });
    initial.rows[0].row.cells.push(tile);
    let mut display = Display::new(
        Vec::new(),
        Graphics::Kitty,
        PredictionPolicy::Never,
        VIEWPORT,
    )?;
    display.set_epoch(1)?;
    assert!(display.install(&initial, &resources)?);
    display.write_status("reconnecting")?;
    display.write_status("")?;
    let mut removed = frame(2, Some(1), Vec::new());
    removed.rows = vec![RowPatch {
        y: 0,
        row: Row::default(),
    }];
    removed.directory = None;
    assert!(display.install(&removed, &BTreeMap::new())?);
    assert!(!display.install(&initial, &resources)?);
    initial.revision = 100;
    initial.epoch = 99;
    assert!(!display.install(&initial, &resources)?);
    let mut mismatch = frame(3, Some(1), Vec::new());
    mismatch.rows.clear();
    assert!(!display.install(&mismatch, &BTreeMap::new())?);
    assert!(display.needs_checkpoint());
    display.set_effect_floor(4);
    display.set_epoch(2)?;
    assert_eq!(display.effects_applied(), 4);
    assert_eq!(display.epoch(), 2);
    let mut checkpoint = frame(4, None, Vec::new());
    checkpoint.epoch = 2;
    checkpoint.directory = None;
    assert!(display.install(&checkpoint, &BTreeMap::new())?);
    assert!(!display.needs_checkpoint());
    assert_eq!(display.revision(), 4);
    let mut term = terminal();
    term.advance_bytes(display.into_inner());
    assert!(visible(&term).iter().all(|line| {
        line.visible_cells()
            .all(|cell| cell.attrs().images().is_none_or(|images| images.is_empty()))
    }));
    assert!(term.get_current_dir().is_none());
    println!(
        "lifecycle: image deletion, stale frames, epoch fencing, checkpoint recovery, effect floor and directory reset verified"
    );
    Ok(())
}

fn escape_actions(bytes: &[u8]) -> Result<(Vec<InputEvent>, Vec<EscapeAction>)> {
    let mut decoder = InputDecoder::new();
    let events: Vec<_> = feed(&mut decoder, bytes)?
        .into_iter()
        .map(|event| {
            let LocalEvent::Input(event) = event else {
                panic!("expected semantic input")
            };
            event
        })
        .collect();
    let mut escape = EscapeSequence::new();
    let actions = events
        .iter()
        .cloned()
        .map(|event| escape.feed(event))
        .collect();
    Ok((events, actions))
}

fn sent_events(actions: Vec<EscapeAction>) -> Vec<InputEvent> {
    actions
        .into_iter()
        .flat_map(|action| match action {
            EscapeAction::Send(events) => events,
            other => panic!("unexpected management action {other:?}"),
        })
        .collect()
}

fn verify_escape_sequences() -> Result<()> {
    let (_, actions) = escape_actions(b"\x1e.")?;
    assert_eq!(
        actions,
        vec![EscapeAction::Send(Vec::new()), EscapeAction::Detach]
    );
    let (_, actions) = escape_actions(b"\x1eq")?;
    assert_eq!(actions[1], EscapeAction::Close);
    let (_, actions) = escape_actions(b"\x1e?")?;
    assert_eq!(actions[1], EscapeAction::Help);
    let (_, actions) = escape_actions(b"\x1e\x1a")?;
    assert_eq!(actions[1], EscapeAction::Suspend);
    let (events, actions) = escape_actions(b"\x1a")?;
    assert_eq!(sent_events(actions), events);
    let (_, actions) = escape_actions(b"\x1b[54;6u\x1b[122;6u")?;
    assert_eq!(actions[1], EscapeAction::Suspend);
    let (_, actions) =
        escape_actions(b"\x1b[94;5u\x1b[94;5:3u\x1b[122;5u\x1b[122;5:2u\x1b[122;5:3u")?;
    assert_eq!(
        actions,
        vec![
            EscapeAction::Send(Vec::new()),
            EscapeAction::Send(Vec::new()),
            EscapeAction::Suspend,
            EscapeAction::Send(Vec::new()),
            EscapeAction::Send(Vec::new()),
        ]
    );
    let (events, actions) = escape_actions(b"\x1ex")?;
    assert_eq!(
        sent_events(actions),
        events,
        "unknown legacy suffix must retain the prefix"
    );
    let (events, actions) = escape_actions(b"\x1e^")?;
    assert_eq!(sent_events(actions), vec![events[0].clone()]);
    let (_, actions) = escape_actions(
        b"\x1b[54;6:1u\x1b[54;6:2u\x1b[54;6:3u\x1b[57442;1:3u\x1b[46;1:1u\x1b[46;1:3u",
    )?;
    assert_eq!(actions[0], EscapeAction::Send(Vec::new()));
    assert_eq!(actions[1], EscapeAction::Send(Vec::new()));
    assert_eq!(actions[2], EscapeAction::Send(Vec::new()));
    assert!(
        matches!(&actions[3], EscapeAction::Send(events) if matches!(&events[0], InputEvent::Key(Key { code: KeyCode::Named(name), phase: KeyPhase::Release, .. }) if name == "LeftControl"))
    );
    assert_eq!(
        actions[4],
        EscapeAction::Detach,
        "prefix release must not cancel the escape"
    );
    assert_eq!(
        actions[5],
        EscapeAction::Send(Vec::new()),
        "consumed suffix release must remain local"
    );
    let (events, actions) =
        escape_actions(b"\x1b[54;6:1u\x1b[54;6:2u\x1b[54;6:3u\x1b[120;1:1u\x1b[120;1:3u")?;
    assert_eq!(
        sent_events(actions),
        events,
        "unknown kitty suffix must replay all prefix phases in order"
    );
    let (events, actions) = escape_actions(b"\x1b[54;6:1u\x1b[54;6:3u\x1b[54;2:1;94u\x1b[54;2:3u")?;
    assert_eq!(
        sent_events(actions),
        events[..2],
        "literal prefix consumes only the second key stroke"
    );
    let (events, actions) = escape_actions(b"\x1b[54;6:1u\x1b[54;6:3u\x1b[113;5:1u")?;
    assert_eq!(
        sent_events(actions),
        events,
        "modified q must remain remote input"
    );
    println!(
        "escape: legacy and kitty commands, prefix phases, modifier releases, literal prefix and unknown-suffix replay verified"
    );
    Ok(())
}

fn main() -> Result<()> {
    let arguments: Vec<_> = std::env::args().skip(1).collect();
    if arguments
        .first()
        .is_some_and(|argument| argument == "--redraw-transcript")
    {
        return verify_redraw_transcript(&arguments[1..]);
    }
    if arguments
        .first()
        .is_some_and(|arg| arg == "--soft-wrap-transcript")
    {
        return verify_soft_wrap_transcript(&arguments[1..]);
    }
    if arguments.first().is_some_and(|arg| arg == "--soft-wrap") {
        return verify_soft_wrap();
    }
    anyhow::ensure!(arguments.is_empty(), "unknown verify_display arguments");
    let mut display = Display::new(
        Vec::new(),
        Graphics::None,
        PredictionPolicy::Never,
        VIEWPORT,
    )?;
    display.write_status("Connect failed")?;
    let mut term = terminal();
    term.advance_bytes(display.into_inner());
    let status: String = visible(&term)[0]
        .visible_cells()
        .map(|cell| cell.str().to_owned())
        .collect();
    assert!(status.starts_with("Connect failed"), "{status:?}");
    println!("connection errors render before the first remote screen");
    verify_color_scheme_input()?;
    verify_soft_wrap()?;
    verify_input()?;
    verify_legacy_roundtrip()?;
    verify_image_layers()?;
    verify_render(Graphics::None)?;
    verify_render(Graphics::Kitty)?;
    verify_render(Graphics::Sixel)?;
    verify_prediction_modes()?;
    verify_cached_redraw()?;
    verify_prediction_boundaries()?;
    verify_prediction_epoch_context()?;
    verify_lifecycle()?;
    verify_escape_sequences()?;
    Ok(())
}

fn verify_legacy_roundtrip() -> Result<()> {
    for (mode, mouse_bytes) in [
        (b"\x1b[?1000h".as_slice(), b"\x1b[M !!\x1b[M#!!".as_slice()),
        (
            b"\x1b[?1000h\x1b[?1006h".as_slice(),
            b"\x1b[<0;1;1M\x1b[<0;1;1m".as_slice(),
        ),
    ] {
        let mut model = TerminalModel::new(Size::default(), false)?;
        model.advance(mode)?;
        let mut decoder = InputDecoder::new();
        let mut encoded = Vec::new();
        for event in feed(&mut decoder, b"\n\x08\x1b[M !!\x1b[M#!!")? {
            if let LocalEvent::Input(event) = event {
                encoded.extend(model.encode_input(&event)?);
            }
        }
        assert_eq!(encoded, [b"\n\x08".as_slice(), mouse_bytes].concat());
        assert!(model.encode_input(&InputEvent::Focus(false))?.is_empty());
    }
    println!(
        "legacy Ctrl-J/Ctrl-H and X10 release survive semantic input and both remote mouse encodings"
    );
    Ok(())
}

fn verify_image_layers() -> Result<()> {
    let mut model = TerminalModel::new(Size::default(), false)?;
    for id in 1..=65 {
        model.advance(
            format!("\x1b[H\x1b_Ga=T,f=24,s=1,v=1,i={id},q=2,C=1,z={id};/wAA\x1b\\").as_bytes(),
        )?;
    }
    let screen = model.snapshot()?;
    let frame = state::frame(1, 1, 0, &screen, None)?;
    transport::validate_frame(&frame)?;
    for graphics in [Graphics::None, Graphics::Kitty] {
        let mut display = Display::new(Vec::new(), graphics, PredictionPolicy::Never, screen.size)?;
        display.set_epoch(1)?;
        assert!(display.install(&frame, &screen.resources)?);
        assert_eq!(
            display
                .screen()
                .unwrap()
                .rows
                .iter()
                .flat_map(|row| &row.cells)
                .map(|cell| cell.images.len())
                .max(),
            Some(65)
        );
    }
    println!(
        "65 static image layers in one cell survive core, frame validation, and display installation"
    );
    Ok(())
}

fn soft_size(cols: u16, rows: u16) -> Size {
    Size {
        cols,
        rows,
        pixel_width: u32::from(cols) * 10,
        pixel_height: u32::from(rows) * 20,
    }
}

fn soft_grid(screen: &Screen, viewport: Size) -> Vec<Vec<Cell>> {
    (0..viewport.rows)
        .map(|y| {
            let mut result = Vec::new();
            let mut x = 0;
            while x < viewport.cols {
                let source = screen
                    .rows
                    .get(usize::from(y))
                    .and_then(|row| row.cells.iter().find(|cell| cell.x == x));
                let mut projected = source.cloned().unwrap_or_else(|| cell(x, " ", 1));
                if x + u16::from(projected.width) > viewport.cols {
                    projected.text = " ".into();
                    projected.width = 1;
                }
                x += u16::from(projected.width);
                result.push(projected);
            }
            result
        })
        .collect()
}

struct SoftDisplay {
    display: Display<Capture>,
    capture: Capture,
    local: TerminalModel,
    offset: usize,
    source: Option<Screen>,
    viewport: Size,
}

impl SoftDisplay {
    fn new(size: Size) -> Result<Self> {
        let capture = Capture::default();
        let mut display = Display::new(
            capture.clone(),
            Graphics::None,
            PredictionPolicy::Adaptive,
            size,
        )?;
        display.set_epoch(1)?;
        Ok(Self {
            display,
            capture,
            local: TerminalModel::new(size, false)?,
            offset: 0,
            source: None,
            viewport: size,
        })
    }

    fn install(&mut self, source: &Screen) -> Result<Frame> {
        let frame = state::frame(
            1,
            self.display.revision() + 1,
            0,
            source,
            self.source
                .as_ref()
                .map(|old| (self.display.revision(), old)),
        )?;
        let encoded = postcard::to_allocvec(&frame)?;
        let decoded: Frame = postcard::from_bytes(&encoded)?;
        transport::validate_frame(&decoded)?;
        assert_eq!(decoded.rows, frame.rows);
        assert!(self.display.install(&decoded, &source.resources)?);
        assert_eq!(self.display.screen().unwrap().rows, source.rows);
        self.source = Some(source.clone());
        Ok(decoded)
    }

    fn check(&mut self, label: &str, expected: &Screen, wraps: &[bool]) -> Result<()> {
        let bytes = self.capture.0.lock().unwrap()[self.offset..].to_vec();
        self.offset += bytes.len();
        let change = self.local.advance(&bytes)?;
        assert!(change.effects.is_empty(), "{label}: paint replayed effects");
        let actual = self.local.snapshot()?;
        assert_eq!(
            soft_grid(&actual, self.viewport),
            soft_grid(expected, self.viewport),
            "{label}: cells/styles"
        );
        assert_eq!(
            actual
                .rows
                .iter()
                .map(|row| row.wrap.is_soft())
                .collect::<Vec<_>>(),
            wraps,
            "{label}: wrap"
        );
        assert_eq!(
            actual.rows.iter().map(|row| row.wrap).collect::<Vec<_>>(),
            expected
                .rows
                .iter()
                .zip(wraps)
                .map(|(row, soft)| { if *soft { row.wrap } else { RowWrap::Hard } })
                .collect::<Vec<_>>(),
            "{label}: wrap provenance"
        );
        assert_eq!(
            (actual.cursor.x, actual.cursor.y),
            (
                expected.cursor.x.min(self.viewport.cols - 1),
                expected.cursor.y.min(self.viewport.rows - 1)
            ),
            "{label}: cursor"
        );
        if let Some(directory) = std::env::var_os("MOSH_VERIFY_EVIDENCE_DIR") {
            let directory = std::path::PathBuf::from(directory);
            std::fs::create_dir_all(&directory)?;
            std::fs::write(directory.join(format!("{label}.tty")), &bytes)?;
            std::fs::write(
                directory.join(format!("{label}.json")),
                serde_json::to_vec_pretty(&serde_json::json!({
                    "viewport": self.viewport, "cells": actual.rows, "cursor": actual.cursor,
                    "tty_bytes": bytes.len(), "canonical_rows": expected.rows,
                }))?,
            )?;
        }
        println!("soft-wrap {label}: {} TTY bytes", bytes.len());
        Ok(())
    }
}

fn verify_soft_wrap() -> Result<()> {
    for cols in [8, 16, 32] {
        let size = soft_size(cols, 8);
        let url = format!("https://example.test/{}", "x".repeat(usize::from(cols) * 2));
        let mut source = TerminalModel::new(size, false)?;
        source.advance(url.as_bytes())?;
        let screen = source.snapshot()?;
        let mut wraps = vec![false; 8];
        for wrapped in wraps.iter_mut().take((url.len() - 1) / usize::from(cols)) {
            *wrapped = true;
        }
        assert_eq!(
            screen
                .rows
                .iter()
                .map(|row| row.wrap.is_soft())
                .collect::<Vec<_>>(),
            wraps
        );
        let mut view = SoftDisplay::new(size)?;
        view.install(&screen)?;
        view.check(&format!("url-soft-{cols}"), &screen, &wraps)?;
        let mut hard = TerminalModel::new(size, false)?;
        for (index, chunk) in url.as_bytes().chunks(usize::from(cols)).enumerate() {
            if index != 0 {
                hard.advance(b"\r\n")?;
            }
            hard.advance(chunk)?;
        }
        let screen = hard.snapshot()?;
        assert!(screen.rows.iter().all(|row| !row.wrap.is_soft()));
        view.install(&screen)?;
        view.check(&format!("url-hard-{cols}"), &screen, &[false; 8])?;
    }
    for (label, cols, trace, wraps) in [
        ("pending", 4, "ABCD", vec![false, false, false, false]),
        ("wide-tail", 4, "ab界Z", vec![true, false, false, false]),
        (
            "wide-overwrite",
            4,
            "1234\r\x1b[2Kab界Z",
            vec![true, false, false, false],
        ),
        ("wide-padding", 4, "abc界Z", vec![true, false, false, false]),
        (
            "wide-padding-color",
            4,
            "abc\x1b[44m界Z",
            vec![true, false, false, false],
        ),
        (
            "wide-padding-real-space",
            4,
            "abc 界Z",
            vec![true, false, false, false],
        ),
        (
            "wide-padding-overwrite",
            4,
            "abc界Z\x1b[1;4H ",
            vec![true, false, false, false],
        ),
        (
            "wide-padding-narrow-successor",
            4,
            "abc界Z\x1b[2;1H\x1b[2KAZ",
            vec![true, false, false, false],
        ),
        ("one-column", 1, "ABC", vec![true, true, false, false]),
        ("two-columns", 2, "界界Z", vec![true, true, false, false]),
        (
            "regional",
            4,
            "abc🇦X\x1b[2;1H🇧",
            vec![true, false, false, false],
        ),
        (
            "styled",
            4,
            "\x1b[38;2;11;22;33mab界\x1b[48;2;44;55;66mZ",
            vec![true, false, false, false],
        ),
        (
            "scroll",
            4,
            "abcdefghijklmnopq",
            vec![true, true, true, false],
        ),
    ] {
        let size = soft_size(cols, 4);
        let mut source = TerminalModel::new(size, false)?;
        source.advance(trace.as_bytes())?;
        let screen = source.snapshot()?;
        assert_eq!(
            screen
                .rows
                .iter()
                .map(|row| row.wrap.is_soft())
                .collect::<Vec<_>>(),
            wraps,
            "{label}: source"
        );
        let mut view = SoftDisplay::new(size)?;
        view.install(&screen)?;
        view.check(label, &screen, &wraps)?;
        view.display.redraw_cached(size)?;
        view.check(&format!("{label}-cached"), &screen, &wraps)?;
    }
    let size = soft_size(4, 4);
    let mut source = TerminalModel::new(size, false)?;
    source.advance("abc\x1b[48;2;17;34;51m界Z".as_bytes())?;
    let mut screen = source.snapshot()?;
    assert_eq!(screen.rows[0].wrap, RowWrap::WidePadding);
    assert_eq!(
        screen.rows[0].cells.last().unwrap().style.bg,
        Color::Rgb([17, 34, 51])
    );
    let mut view = SoftDisplay::new(size)?;
    view.install(&screen)?;
    view.check(
        "padding-color-initial",
        &screen,
        &[true, false, false, false],
    )?;
    source.advance(b"\x1b[2;1H\x1b[2KAZ")?;
    screen = source.snapshot()?;
    assert_eq!(screen.rows[0].wrap, RowWrap::WidePadding);
    let delta = view.install(&screen)?;
    assert_eq!(
        delta.rows.iter().map(|row| row.y).collect::<Vec<_>>(),
        vec![1]
    );
    view.check(
        "padding-narrow-delta",
        &screen,
        &[true, false, false, false],
    )?;
    view.display.redraw_cached(size)?;
    view.check(
        "padding-narrow-cached",
        &screen,
        &[true, false, false, false],
    )?;
    source.advance(b"\x1b[1;4H ")?;
    screen = source.snapshot()?;
    assert_eq!(screen.rows[0].wrap, RowWrap::Soft);
    view.install(&screen)?;
    view.check(
        "padding-to-user-space",
        &screen,
        &[true, false, false, false],
    )?;
    let mut clipped = SoftDisplay::new(soft_size(3, 4))?;
    clipped.install(&source.snapshot()?)?;
    clipped.check("padding-clipped", &screen, &[false; 4])?;
    let deletion_size = soft_size(16, 6);
    let mut deletion = TerminalModel::new(deletion_size, false)?;
    deletion.advance("\x1b[4;1Hhttps://e.test/界Z".as_bytes())?;
    let mut deletion_view = SoftDisplay::new(deletion_size)?;
    deletion_view.install(&deletion.snapshot()?)?;
    deletion_view.check(
        "partial-delete-initial",
        &deletion.snapshot()?,
        &[false, false, false, true, false, false],
    )?;
    deletion.advance(b"\x1b[?69h\x1b[1;4s\x1b[4;1H\x1b[P\x1b[?69l")?;
    let deleted = deletion.snapshot()?;
    assert_eq!(deleted.rows[3].wrap, RowWrap::Hard);
    let delta = deletion_view.install(&deleted)?;
    assert_eq!(delta.rows.len(), 1);
    assert_eq!(delta.rows[0].y, 3);
    deletion_view.check("partial-delete-hard", &deleted, &[false; 6])?;
    let mut insertion = TerminalModel::new(deletion_size, false)?;
    insertion.advance("\x1b[4;1Hhttps://e.test/界Z".as_bytes())?;
    let mut insertion_view = SoftDisplay::new(deletion_size)?;
    insertion_view.install(&insertion.snapshot()?)?;
    insertion_view.check(
        "partial-insert-initial",
        &insertion.snapshot()?,
        &[false, false, false, true, false, false],
    )?;
    insertion.advance(b"\x1b[?69h\x1b[1;4s\x1b[4;2H\x1b[@\x1b[?69l")?;
    let inserted = insertion.snapshot()?;
    assert_eq!(inserted.rows[3].wrap, RowWrap::WidePadding);
    let delta = insertion_view.install(&inserted)?;
    assert_eq!(delta.rows.len(), 1);
    assert_eq!(delta.rows[0].y, 3);
    insertion_view.check(
        "partial-insert-keeps-padding",
        &inserted,
        &[false, false, false, true, false, false],
    )?;
    let size = soft_size(8, 4);
    let mut source = TerminalModel::new(size, false)?;
    source.advance(b"abcdefghijklmnopq\x1b[2;2H")?;
    let mut screen = source.snapshot()?;
    screen.prediction.echo_enabled = true;
    screen.prediction.eligible = true;
    let mut view = SoftDisplay::new(size)?;
    view.install(&screen)?;
    view.check("delta-initial", &screen, &[true, true, false, false])?;
    for soft in [false, true] {
        screen.rows[0].wrap = if soft { RowWrap::Soft } else { RowWrap::Hard };
        let delta = view.install(&screen)?;
        assert_eq!(delta.rows.len(), 1);
        assert_eq!(delta.rows[0].y, 0);
        let wire_bytes = postcard::to_allocvec(&delta)?.len();
        let row_bytes = postcard::to_allocvec(&delta.rows[0].row)?.len();
        println!(
            "wrap-only delta soft={soft}: {wire_bytes} frame bytes, {row_bytes} complete Row bytes, 1 wrap metadata byte"
        );
        view.check(
            if soft {
                "delta-hard-to-soft"
            } else {
                "delta-soft-to-hard"
            },
            &screen,
            &[soft, true, false, false],
        )?;
    }
    screen.rows[1].cells[0].text = "J".into();
    let delta = view.install(&screen)?;
    assert_eq!(delta.rows.len(), 1);
    assert_eq!(delta.rows[0].y, 1);
    view.check("next-head-only", &screen, &[true, true, false, false])?;
    view.display.predict(1, &printable('P'))?;
    let mut predicted = screen.clone();
    predicted.rows[1].cells[1].text = "P".into();
    predicted.rows[1].cells[1].style = Style {
        underline: 1,
        ..Style::default()
    };
    predicted.cursor.x += 1;
    view.check("active-prediction", &predicted, &[true, true, false, false])?;
    view.display.redraw_cached(size)?;
    view.check("prediction-ctrl-l", &screen, &[true, true, false, false])?;
    view.display.predict(2, &printable('Q'))?;
    view.check(
        "active-prediction-again",
        &{
            let mut s = predicted.clone();
            s.rows[1].cells[1].text = "Q".into();
            s
        },
        &[true, true, false, false],
    )?;
    view.display.predict(3, &InputEvent::Focus(true))?;
    view.check("prediction-rollback", &screen, &[true, true, false, false])?;
    view.display.write_status("!!")?;
    let mut status = screen.clone();
    for x in [6, 7] {
        status.rows[0].cells[x].text = "!".into();
        status.rows[0].cells[x].style = Style {
            flags: 16,
            ..Style::default()
        };
    }
    view.check("status-on", &status, &[false, true, false, false])?;
    assert!(view.display.screen().unwrap().rows[0].wrap.is_soft());
    view.display.write_status("")?;
    view.check("status-off", &screen, &[true, true, false, false])?;
    for cols in [6, 10, 8] {
        let viewport = soft_size(cols, 4);
        view.local.resize(viewport)?;
        view.viewport = viewport;
        view.display.set_viewport(viewport)?;
        view.display.write_status("!")?;
        view.display.write_status("")?;
        view.display.redraw_cached(viewport)?;
        let before = view.capture.0.lock().unwrap().len();
        if cols != 8 {
            view.display.predict(4, &printable('R'))?;
            assert_eq!(view.capture.0.lock().unwrap().len(), before);
        }
        view.check(
            &format!("viewport-{cols}"),
            &screen,
            &[cols == 8, cols == 8, false, false],
        )?;
        assert_eq!(view.display.screen().unwrap().size, size);
    }
    let viewport = soft_size(8, 1);
    view.local.resize(viewport)?;
    view.viewport = viewport;
    view.display.redraw_cached(viewport)?;
    view.check("viewport-bottom", &screen, &[false])?;
    let before = view.capture.0.lock().unwrap().len();
    view.display.predict(5, &printable('R'))?;
    assert_eq!(view.capture.0.lock().unwrap().len(), before);
    let canonical = view.display.screen().unwrap().rows.clone();
    let (cache, _) = view.display.into_cached();
    view.display = cache.bind(view.capture.clone());
    view.local.resize(size)?;
    view.viewport = size;
    view.display.redraw_cached(size)?;
    view.check("rebind-cache", &screen, &[true, true, false, false])?;
    assert_eq!(view.display.screen().unwrap().rows, canonical);
    let mut rejected = state::frame(0, 99, 0, &screen, None)?;
    let before = view.capture.0.lock().unwrap().len();
    assert!(!view.display.install(&rejected, &screen.resources)?);
    rejected.epoch = 1;
    rejected.base = Some(999);
    assert!(!view.display.install(&rejected, &screen.resources)?);
    rejected.base = None;
    rejected.rows[0].row.cells[0].width = 0;
    assert!(view.display.install(&rejected, &screen.resources).is_err());
    assert_eq!(view.capture.0.lock().unwrap().len(), before);
    assert!(
        view.display
            .redraw_cached(Size { cols: 0, ..size })
            .is_err()
    );
    assert!(
        Display::new(
            Vec::new(),
            Graphics::None,
            PredictionPolicy::Never,
            Size { rows: 0, ..size }
        )
        .is_err()
    );
    let mut synthetic = screen.clone();
    synthetic.rows[0].cells = vec![cell(2, "G", 1)];
    synthetic.rows[1].cells.clear();
    synthetic.rows[3].wrap = RowWrap::Soft;
    let mut view = SoftDisplay::new(size)?;
    view.install(&synthetic)?;
    view.check("gap-short-bottom", &synthetic, &[true, true, false, false])?;
    assert!(view.display.screen().unwrap().rows[3].wrap.is_soft());
    let mut wide = TerminalModel::new(size, false)?;
    wide.advance("123456界Z".as_bytes())?;
    let wide = wide.snapshot()?;
    let mut view = SoftDisplay::new(soft_size(7, 4))?;
    view.install(&wide)?;
    view.check("wide-clip", &wide, &[false; 4])?;
    for graphics in [Graphics::Kitty, Graphics::Sixel] {
        let mut model = TerminalModel::new(size, false)?;
        model.advance(
            b"abcdefghijklmnopq\x1b[3;3H\x1b_Ga=T,f=32,s=1,v=1,i=9,c=1,r=1,C=1;/wAA/w==\x1b\\\x1b[4;2H\x1b[2 q",
        )?;
        let source = model.snapshot()?;
        let capture = Capture::default();
        let mut display = Display::new(capture.clone(), graphics, PredictionPolicy::Never, size)?;
        display.set_epoch(1)?;
        display.install(&state::frame(1, 1, 0, &source, None)?, &source.resources)?;
        let mut local = TerminalModel::new(size, false)?;
        local.advance(&capture.0.lock().unwrap())?;
        for (id, kind) in [
            EffectKind::Bell,
            EffectKind::ClipboardWrite {
                selection: "c".into(),
                data: "once".into(),
            },
            EffectKind::Notification {
                title: "".into(),
                body: "once".into(),
            },
        ]
        .into_iter()
        .enumerate()
        {
            display.apply_effect(
                &Effect {
                    id: id as u64 + 1,
                    after: 1,
                    kind,
                },
                false,
            )?;
        }
        let before = capture.0.lock().unwrap().len();
        display.redraw_cached(size)?;
        let bytes = capture.0.lock().unwrap()[before..].to_vec();
        assert!(local.advance(&bytes)?.effects.is_empty());
        assert!(!String::from_utf8_lossy(&bytes).contains("\x1b]133;"));
        let actual = local.snapshot()?;
        let strip_images = |screen: &Screen| {
            soft_grid(screen, size)
                .into_iter()
                .map(|row| {
                    row.into_iter()
                        .map(|mut cell| {
                            cell.images.clear();
                            cell
                        })
                        .collect::<Vec<_>>()
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(
            strip_images(&actual),
            strip_images(&source),
            "{graphics:?} cells/styles"
        );
        assert_eq!(
            actual
                .rows
                .iter()
                .map(|row| row.wrap.is_soft())
                .collect::<Vec<_>>(),
            vec![true, true, false, false]
        );
        assert_eq!(actual.cursor, source.cursor);
        assert!(!actual.resources.is_empty());
        assert!(actual.resources.values().all(|resource| {
            resource
                .rgba
                .as_chunks::<4>()
                .0
                .iter()
                .all(|pixel| *pixel == [255, 0, 0, 255])
        }));
        assert_eq!(display.effects_applied(), 3);
        println!(
            "soft-wrap cached {graphics:?}: cells/styles/cursor/wrap/image pixels and no one-shot effect replay passed; {} TTY bytes",
            bytes.len()
        );
    }
    let mut view = SoftDisplay::new(size)?;
    view.install(&screen)?;
    view.check("expiry-base", &screen, &[true, true, false, false])?;
    view.display.predict(9, &printable('P'))?;
    view.check("expiry-active", &predicted, &[true, true, false, false])?;
    std::thread::sleep(Duration::from_millis(760));
    view.display.tick()?;
    view.check("expiry-rollback", &screen, &[true, true, false, false])?;
    view.display.set_epoch(2)?;
    let checkpoint = state::frame(2, view.display.revision() + 1, 0, &screen, None)?;
    view.display.install(&checkpoint, &screen.resources)?;
    view.check("reconnect-checkpoint", &screen, &[true, true, false, false])?;
    let mut history = screen.clone();
    history.size = soft_size(8, 2);
    history.rows.truncate(2);
    history.rows[0].stable_id = 10;
    history.rows[1].stable_id = 11;
    history.markers = vec![
        ShellMarker {
            row: 0,
            column: 0,
            kind: "A".into(),
            status: None,
        },
        ShellMarker {
            row: 11,
            column: 2,
            kind: "B".into(),
            status: None,
        },
    ];
    let mut view = SoftDisplay::new(size)?;
    view.install(&history)?;
    let output = view.capture.0.lock().unwrap().clone();
    assert!(
        !String::from_utf8_lossy(&output).contains("\x1b]133;A"),
        "padding must not match historical marker row zero"
    );
    assert_eq!(
        String::from_utf8_lossy(&output)
            .matches("\x1b]133;B")
            .count(),
        1
    );
    view.install(&history)?;
    view.display.redraw_cached(size)?;
    assert_eq!(
        String::from_utf8_lossy(&view.capture.0.lock().unwrap())
            .matches("\x1b]133;B")
            .count(),
        1
    );
    println!(
        "soft-wrap production painter: exact cells/styles/cursor and outgoing connections passed; native selection/clipboard unverified"
    );
    Ok(())
}

fn verify_soft_wrap_transcript(arguments: &[String]) -> Result<()> {
    anyhow::ensure!(
        arguments.len() == 2,
        "expected transcript and soft-wrap specification"
    );
    let bytes = std::fs::read(&arguments[0])?;
    let spec: serde_json::Value = serde_json::from_slice(&std::fs::read(&arguments[1])?)?;
    let source_steps = spec["source_steps"].as_array().unwrap();
    let source_size: Size = serde_json::from_value(source_steps[0]["size"].clone())?;
    let mut local = TerminalModel::new(Size::default(), false)?;
    let mut offset = 0;
    let mut viewport = Size::default();
    for resize in spec["resizes"].as_array().unwrap() {
        let next = resize["offset"].as_u64().unwrap() as usize;
        anyhow::ensure!(
            next >= offset && next <= bytes.len(),
            "invalid transcript resize offset"
        );
        local.advance(&bytes[offset..next])?;
        viewport = serde_json::from_value(resize["size"].clone())?;
        local.resize(viewport)?;
        offset = next;
    }
    local.advance(&bytes[offset..])?;
    let actual = local.snapshot()?;
    let mut model = TerminalModel::new(source_size, false)?;
    for step in source_steps {
        model.resize(serde_json::from_value(step["size"].clone())?)?;
        if let Some(path) = step["source_file"].as_str() {
            model.advance(&std::fs::read(path)?)?;
        }
    }
    let expected = model.snapshot()?;
    let start = usize::from(spec["status"].as_bool().unwrap_or(false));
    assert_eq!(
        &soft_grid(&actual, viewport)[start..],
        &soft_grid(&expected, viewport)[start..],
        "CLI cells/styles"
    );
    assert_eq!(
        (actual.cursor.x, actual.cursor.y),
        (
            expected.cursor.x.min(viewport.cols - 1),
            expected.cursor.y.min(viewport.rows - 1)
        ),
        "CLI cursor"
    );
    let flags: Vec<bool> = serde_json::from_value(spec["wraps"].clone())?;
    assert_eq!(
        actual
            .rows
            .iter()
            .map(|row| row.wrap.is_soft())
            .collect::<Vec<_>>(),
        flags,
        "CLI local wraps"
    );
    let frame = state::frame(1, 1, 0, &expected, None)?;
    println!(
        "{}",
        serde_json::to_string(&serde_json::json!({
            "tty_bytes": bytes.len(), "reconstructed_frame_bytes": postcard::to_allocvec(&frame)?.len(),
            "reconstructed_row_metadata_bytes": frame.rows.len(), "source_rows": expected.rows,
            "local_rows": actual.rows, "cursor": actual.cursor, "viewport": viewport,
            "native_selection_clipboard": "unverified",
        }))?
    );
    Ok(())
}

/// Encodes mono 16-bit signed little-endian PCM samples into a standard
/// 44-byte RIFF/WAVE container.
pub fn pcm16_to_wav(samples: &[i16], sample_rate: u32) -> Vec<u8> {
    let num_channels: u16 = 1;
    let bits_per_sample: u16 = 16;
    let block_align: u16 = num_channels * (bits_per_sample / 8);
    let byte_rate: u32 = sample_rate * u32::from(block_align);
    let data_bytes: u32 = (samples.len() * 2) as u32;
    let riff_chunk_size: u32 = 36 + data_bytes;

    let mut out = Vec::with_capacity(44 + samples.len() * 2);

    // RIFF header
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&riff_chunk_size.to_le_bytes());
    out.extend_from_slice(b"WAVE");

    // fmt subchunk (PCM = 1)
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&num_channels.to_le_bytes());
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&block_align.to_le_bytes());
    out.extend_from_slice(&bits_per_sample.to_le_bytes());

    // data subchunk
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_bytes.to_le_bytes());

    for &sample in samples {
        out.extend_from_slice(&sample.to_le_bytes());
    }

    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encodes_valid_44_byte_wav_header_and_s16le_payload() {
        let samples = [0i16, 1000, -1000, i16::MAX, i16::MIN];
        let wav = pcm16_to_wav(&samples, 16_000);

        assert_eq!(wav.len(), 44 + samples.len() * 2);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(
            u32::from_le_bytes(wav[4..8].try_into().unwrap()),
            36 + (samples.len() * 2) as u32
        );
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(&wav[12..16], b"fmt ");
        assert_eq!(u32::from_le_bytes(wav[16..20].try_into().unwrap()), 16);
        assert_eq!(u16::from_le_bytes(wav[20..22].try_into().unwrap()), 1); // PCM
        assert_eq!(u16::from_le_bytes(wav[22..24].try_into().unwrap()), 1); // Mono
        assert_eq!(u32::from_le_bytes(wav[24..28].try_into().unwrap()), 16_000);
        assert_eq!(u32::from_le_bytes(wav[28..32].try_into().unwrap()), 32_000); // ByteRate
        assert_eq!(u16::from_le_bytes(wav[32..34].try_into().unwrap()), 2); // BlockAlign
        assert_eq!(u16::from_le_bytes(wav[34..36].try_into().unwrap()), 16); // BitsPerSample
        assert_eq!(&wav[36..40], b"data");
        assert_eq!(
            u32::from_le_bytes(wav[40..44].try_into().unwrap()),
            (samples.len() * 2) as u32
        );

        // Verify s16le sample payload round-trip
        for (i, &expected) in samples.iter().enumerate() {
            let offset = 44 + i * 2;
            let decoded = i16::from_le_bytes([wav[offset], wav[offset + 1]]);
            assert_eq!(decoded, expected);
        }
    }

    #[test]
    fn encodes_empty_pcm_to_44_byte_wav() {
        let wav = pcm16_to_wav(&[], 16_000);
        assert_eq!(wav.len(), 44);
        assert_eq!(u32::from_le_bytes(wav[4..8].try_into().unwrap()), 36);
        assert_eq!(u32::from_le_bytes(wav[40..44].try_into().unwrap()), 0);
    }
}

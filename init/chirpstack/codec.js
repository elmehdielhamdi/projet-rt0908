// Codec ChirpStack des nœuds LoRaWAN : decodeUplink remplit le champ « object » de l'événement « up ».
// Valeurs multi-octets gros-boutistes.

function readUint16(bytes, i) {
  return (bytes[i] << 8) | bytes[i + 1];
}

function readInt16(bytes, i) {
  var v = readUint16(bytes, i);
  return v >= 0x8000 ? v - 0x10000 : v;
}

// 7 octets à partir de i : température int16 (0,01 °C) | humidité uint16 (0,01 %)
// | pression uint16 (0,1 hPa) | batterie uint8 (%).
function decodeMeasure(bytes, i) {
  return {
    temperature: readInt16(bytes, i) / 100,
    humidity: readUint16(bytes, i + 2) / 100,
    pressure: readUint16(bytes, i + 4) / 10,
    battery: bytes[i + 6],
  };
}

function decodeUplink(input) {
  var bytes = input.bytes;

  if (input.fPort === 1) {
    if (bytes.length !== 7) {
      return { errors: ["port 1 : 7 octets attendus, " + bytes.length + " reçus"] };
    }
    return { data: decodeMeasure(bytes, 0) };
  }

  // Port 2 : jeton uint16 | les 7 octets de mesure.
  if (input.fPort === 2) {
    if (bytes.length !== 9) {
      return { errors: ["port 2 : 9 octets attendus, " + bytes.length + " reçus"] };
    }
    var data = decodeMeasure(bytes, 2);
    data.query_token = readUint16(bytes, 0);
    return { data: data };
  }

  return { errors: ["port " + input.fPort + " inconnu"] };
}

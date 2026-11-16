// Codec de charge utile des nœuds LoRaWAN du TP (contrat, section 4.1).
//
// ChirpStack exécute ce script (moteur QuickJS) pour chaque trame montante
// et place le résultat de decodeUplink dans le champ « object » de l'événement
// « up ». Toutes les valeurs multi-octets sont gros-boutistes.
//
// Port 1 (mesure périodique), 7 octets :
//   [0..1] température  int16  en centièmes de °C
//   [2..3] humidité     uint16 en centièmes de %
//   [4..5] pression     uint16 en dixièmes de hPa
//   [6]    batterie     uint8  en %
// Port 2 (réponse à une interrogation), 9 octets :
//   [0..1] jeton        uint16, puis les 7 octets du port 1
//
// Message descendant d'interrogation, port 10, 3 octets : 0x01 puis le jeton uint16.

function readUint16(bytes, i) {
  return (bytes[i] << 8) | bytes[i + 1];
}

function readInt16(bytes, i) {
  var v = readUint16(bytes, i);
  return v >= 0x8000 ? v - 0x10000 : v;
}

// Décode les 7 octets de mesure à partir de l'indice i.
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

// Facultatif : permet de publier {"object": {"query_token": 4711}} au lieu
// des octets bruts sur le topic command/down. L'API du TP publie les octets.
function encodeDownlink(input) {
  var token = input.data.query_token;
  if (typeof token !== "number" || token < 1 || token > 65535) {
    return { errors: ["query_token doit être un entier de 1 à 65535"] };
  }
  return { fPort: 10, bytes: [0x01, (token >> 8) & 0xff, token & 0xff] };
}

// Pour les tests sous Node.js uniquement (ChirpStack ignore cette ligne,
// « module » n'existe pas dans son moteur).
if (typeof module !== "undefined") {
  module.exports = { decodeUplink: decodeUplink, encodeDownlink: encodeDownlink };
}

const mqtt = require('mqtt');
const { InfluxDB, Point } = require('@influxdata/influxdb-client');

// ── Konfigurasi InfluxDB ──
const INFLUX_URL = 'http://localhost:8086';
const INFLUX_TOKEN = process.env.INFLUX_TOKEN;
const INFLUX_ORG = 'hydroponic';
const INFLUX_BUCKET = 'sensor_iot';

const influxDB = new InfluxDB({ url: INFLUX_URL, token: INFLUX_TOKEN });
const writeApi = influxDB.getWriteApi(INFLUX_ORG, INFLUX_BUCKET);

// ── Konfigurasi MQTT ──
const client = mqtt.connect(process.env.MQTT_URL);

client.on('connect', () => {
  console.log('Terhubung ke MQTT broker');
  client.subscribe('sensor/#', (err) => {
    if (!err) console.log('Subscribe ke topic sensor/# berhasil');
  });
});

client.on('message', (topic, message) => {
  const payload = message.toString();
  console.log(`Pesan diterima [${topic}]: ${payload}`);

  try {
    const data = JSON.parse(payload);

    const point = new Point('sensor_data')
      .tag('topic', topic);

    // Tambahkan semua field numerik dari payload JSON
    for (const key in data) {
      if (typeof data[key] === 'number') {
        point.floatField(key, data[key]);
      } else {
        point.tag(key, String(data[key]));
      }
    }

    writeApi.writePoint(point);
    writeApi.flush().catch(e => console.error('Gagal simpan ke InfluxDB:', e));

  } catch (e) {
    console.error('Payload bukan JSON valid, dilewati:', payload);
  }
});

client.on('error', (err) => {
  console.error('MQTT error:', err);
});

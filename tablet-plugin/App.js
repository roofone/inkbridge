import React, {useEffect, useState} from 'react';
import {Pressable, StyleSheet, Text, View} from 'react-native';
import {PluginManager} from 'sn-plugin-lib';

// Only shown when a mark couldn't be drawn.
let message = '';
let refresh = null;

export function setMessage(text) {
  message = text;
  refresh?.(text);
}

export default function App() {
  const [text, setText] = useState(message);
  useEffect(() => {
    refresh = setText;
    setText(message);
    return () => {
      refresh = null;
    };
  }, []);
  return (
    <View style={styles.page}>
      <Text style={styles.title}>InkBridge</Text>
      <Text style={styles.text}>{text || 'Nothing to report.'}</Text>
      <Pressable style={styles.button} onPress={() => PluginManager.closePluginView()}>
        <Text style={styles.text}>Close</Text>
      </Pressable>
    </View>
  );
}

const styles = StyleSheet.create({
  page: {flex: 1, justifyContent: 'center', padding: 48, backgroundColor: '#ffffff'},
  title: {fontSize: 28, fontWeight: '600', color: '#000000', marginBottom: 16},
  text: {fontSize: 20, color: '#000000'},
  button: {
    alignSelf: 'flex-start',
    marginTop: 32,
    paddingHorizontal: 24,
    paddingVertical: 12,
    borderWidth: 2,
    borderColor: '#000000',
  },
});
